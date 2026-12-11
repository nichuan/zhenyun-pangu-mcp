"""猪齿鱼(Choerodon)集成 —— 完全自包含、真实可用。

登录采用四步纯 HTTP 流程(移植自 raycast choerodon 插件,无需 Playwright/验证码):
  1. GET  {base}/oauth/choerodon/login  → 提取 RSA 公钥(data-publicKey)+ JSESSIONID cookie
  2. RSA-PKCS1v15 加密密码
  3. POST {base}/oauth/login(表单)       → 302 Location
  4. 手动跟随重定向链,从 Location 提取 access_token

API 采用真实网关 open-gateway.going-link.com 的真实路径:
  - 项目列表:POST /cbase/choerodon/v1/organizations/{oid}/users/{uid}/projects/paging
  - 工作列表:POST /agile/v2/projects/{pid}/issues/work_list
  - 工单详情:GET  /agile/v1/projects/{pid}/issues/{issueId}
  - 用户搜索:POST /agile/v1/projects/{pid}/issues/users
  - 状态映射:GET  /agile/v1/projects/{pid}/schemes/query_status_by_project_id
  - 附件下载:GET  /hfle/v1/files/redirect-url

配置(从 .env 读取):CHOERODON_BASE_URL / CHOERODON_ORG_ID / CHOERODON_TENANT_ID /
CHOERODON_PROJECT_ID / CHOERODON_USERNAME / CHOERODON_PASSWORD / CHOERODON_TOKEN_CACHE
"""

from __future__ import annotations

import base64
from html import escape
import json
import os
import re
import tempfile
import time
from typing import Any, Optional
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_der_public_key

from . import config

BASE_URL = config.CHOERODON_BASE_URL.rstrip("/")
ORGANIZATION_ID = config.CHOERODON_ORG_ID
TENANT_ID = config.CHOERODON_TENANT_ID
DEFAULT_PROJECT_ID = config.CHOERODON_PROJECT_ID
TOKEN_CACHE = config.CHOERODON_TOKEN_CACHE

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# 登录 & Token 管理
# ---------------------------------------------------------------------------


class ChoerodonError(Exception):
    pass


# 缓存 token 的有效期(秒)。猪齿鱼主键加密依赖会话一致性:
# 若频繁重新登录换 token,会导致列表/详情用不同会话的 issueId 解密失败。
# 因此缓存有效期设 8 小时,期间稳定复用同一 token。
TOKEN_TTL = 8 * 3600

# 仅缓存当前账号的项目目录，不缓存任务；权限或项目编码变化最多延迟 5 分钟。
PROJECT_CACHE_TTL = 5 * 60
_PROJECT_CACHE: dict[tuple[str, str, str], tuple[float, list[dict]]] = {}
ISSUE_PREFIX_ALIASES = {"sass": "saas"}


def _load_cached_token() -> Optional[str]:
    try:
        if os.path.exists(TOKEN_CACHE):
            # 兼容旧版本缓存，避免已有 token 文件继续保持宽权限。
            try:
                os.chmod(TOKEN_CACHE, 0o600)
            except OSError:
                pass
        with open(TOKEN_CACHE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if time.time() < data.get("expires_at", 0):
            return data.get("access_token")
    except Exception:
        return None
    return None


def _save_token(token: str, ttl: int = TOKEN_TTL):
    temp_name: str | None = None
    try:
        os.makedirs(os.path.dirname(TOKEN_CACHE) or ".", exist_ok=True)
        cache_dir = os.path.dirname(os.path.abspath(TOKEN_CACHE))
        fd, temp_name = tempfile.mkstemp(prefix=".choerodon-token.", dir=cache_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.chmod(temp_name, 0o600)
            json.dump({"access_token": token, "expires_at": time.time() + ttl}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_name, TOKEN_CACHE)
        os.chmod(TOKEN_CACHE, 0o600)
    except OSError:
        if temp_name:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def _clear_token_cache():
    _PROJECT_CACHE.clear()
    try:
        if os.path.exists(TOKEN_CACHE):
            os.remove(TOKEN_CACHE)
    except Exception:
        pass


def _login() -> str:
    """四步纯 HTTP 登录,返回 access_token。"""
    username = config.CHOERODON_USERNAME
    password = config.CHOERODON_PASSWORD
    if not username or not password:
        raise ChoerodonError(
            "未配置猪齿鱼凭据:请在 .env 设置 CHOERODON_USERNAME / CHOERODON_PASSWORD"
        )
    s = requests.Session()
    try:
        # Step1: 获取登录页,RSA 公钥 + cookie
        r1 = s.get(f"{BASE_URL}/oauth/choerodon/login",
                   headers={"User-Agent": UA}, allow_redirects=False, timeout=30)
        r1.raise_for_status()
        m = re.search(r'data-publicKey="([^"]*)"', r1.text)
        if not m or not m.group(1):
            raise ChoerodonError("登录失败:未从登录页获取到 RSA 公钥,请检查 CHOERODON_BASE_URL")
        public_key = m.group(1)

        # Step2: RSA-PKCS1v15 加密密码
        try:
            pub = load_der_public_key(base64.b64decode(public_key), default_backend())
            encrypted = base64.b64encode(
                pub.encrypt(password.encode("utf-8"), padding.PKCS1v15())
            ).decode()
        except Exception as e:
            raise ChoerodonError(f"登录失败:密码 RSA 加密异常 ({e})") from e

        # Step3: POST /oauth/login
        r3 = s.post(
            f"{BASE_URL}/oauth/login",
            data={"username": username, "password": encrypted},
            headers={
                "User-Agent": UA,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": BASE_URL,
                "Referer": f"{BASE_URL}/oauth/choerodon/login",
            },
            allow_redirects=False,
            timeout=30,
        )
        location = r3.headers.get("Location")
        if not location:
            raise ChoerodonError(
                f"登录失败:未收到 302 Location(HTTP {r3.status_code})。账密错误或平台不可用"
            )

        # Step4: 跟随重定向链,提取 access_token
        cur = urljoin(f"{BASE_URL}/", location)
        redirect_status = r3.status_code
        for _ in range(6):
            m = re.search(r"access_token=([^&#]+)", cur)
            if m:
                return m.group(1)

            target = urlsplit(cur)
            base = urlsplit(BASE_URL)
            login_path = f"{base.path.rstrip('/')}/oauth/choerodon/login"
            if (
                target.scheme == base.scheme
                and target.netloc.lower() == base.netloc.lower()
                and target.path.rstrip("/") == login_path
            ):
                login_type = parse_qs(target.query).get("type", [""])[0]
                login_modes = {"account": "账号密码", "sms": "短信验证码"}
                mode_detail = (
                    f"，登录模式为{login_modes[login_type]}"
                    if login_type in login_modes
                    else ""
                )
                raise ChoerodonError(
                    "登录失败:猪齿鱼未完成登录并退回登录页"
                    f"(HTTP {redirect_status}{mode_detail}),未签发 access_token;"
                    "请核对凭据有效性和账号登录策略"
                )

            r4 = s.get(cur, headers={"User-Agent": UA}, allow_redirects=False, timeout=30)
            next_location = r4.headers.get("Location")
            if not next_location:
                raise ChoerodonError(
                    f"登录失败:重定向链在 HTTP {r4.status_code} 结束,未返回 access_token"
                )
            cur = urljoin(cur, next_location)
            redirect_status = r4.status_code
        raise ChoerodonError("登录失败:未能从重定向链中提取 access_token")
    except requests.RequestException as e:
        raise ChoerodonError(f"登录失败:网络错误 ({e})") from e


def _verify_token(token: str) -> bool:
    """轻量校验 token 是否真的可用(避免缓存到登录返回但实际失效的 token)。"""
    try:
        r = requests.get(
            f"{BASE_URL}/iam/choerodon/v1/users/self",
            headers=_headers(token, content_type=False),
            timeout=15, allow_redirects=False,
        )
        return r.status_code == 200
    except Exception:
        return False


def get_access_token(force_refresh: bool = False) -> str:
    """获取 token:复用有效期内的缓存,仅当缓存过期或 API 返回 401 时重新登录。

    缓存策略:
      - 缓存文件存在且未超 TOKEN_TTL(8h) → 直接复用,不发起登录或额外校验请求
      - 缓存不存在或已过期 → 走 _login()
      - 新登录拿到的 token 会做一次轻量连通性校验,确认可用后才写入缓存
      - 运行时若服务端返回 401(被动失效),由 _request 清缓存并按请求安全性重登
    """
    if not force_refresh:
        cached = _load_cached_token()
        if cached:
            return cached
    token = _login()
    if not _verify_token(token):
        raise ChoerodonError("登录成功但 token 校验失败,猪齿鱼平台可能暂不可用")
    _save_token(token)
    return token


def _headers(token: str, content_type: bool = False) -> dict:
    h = {
        "Accept": "application/json",
        "Authorization": f"bearer {token}",
        "H-Menu-Id": config.CHOERODON_MENU_ID,
        "H-Tenant-Id": TENANT_ID,
        "User-Agent": UA,
    }
    if content_type:
        h["Content-Type"] = "application/json"
    return h


def _request(method: str, path: str, *, params: Optional[dict] = None,
             json_body: Any = None, data: Optional[dict] = None,
             timeout: int = 30, retry_401: bool = True) -> Any:
    """统一请求；可关闭 401 自动重试，避免创建类写请求重复发送。"""
    def do(token):
        try:
            return requests.request(
                method, f"{BASE_URL}{path}",
                params=params, json=json_body, data=data,
                headers=_headers(token, content_type=(json_body is not None)),
                timeout=timeout, allow_redirects=False,
            )
        except requests.RequestException as e:
            # 统一转成 ChoerodonError，让上层按可重试的外部依赖错误处理。
            raise ChoerodonError(f"API 请求网络错误 {method} {path}: {e}") from e
    resp = do(get_access_token())
    if resp.status_code == 401:
        _clear_token_cache()
        if retry_401:
            resp = do(get_access_token())
            if resp.status_code == 401:
                _clear_token_cache()
    # 2xx 均视为成功:200 OK / 201 Created(POST 创建) / 204 No Content 等。
    # 注意:猪齿鱼创建类接口常返回 201,此前误把非 200 当失败,导致"实际成功却报错"。
    if not (200 <= resp.status_code < 300):
        raise ChoerodonError(
            f"API 请求失败 {resp.status_code} {method} {path}: {resp.text[:300]}"
        )
    # 204/无响应体时无法解析 JSON,直接返回空 dict
    if not resp.content or not resp.text.strip():
        return {}
    try:
        return resp.json()
    except ValueError as e:
        raise ChoerodonError(f"API 响应解析失败 {path}: {e}") from e


def _list(data: Any) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        c = data.get("content")
        if isinstance(c, list):
            return c
    return []


# ---------------------------------------------------------------------------
# 业务能力(移植 raycast api.ts 的真实 API 语义)
# ---------------------------------------------------------------------------


def _split_issue_num(issue_num: str) -> tuple[str, str]:
    """从完整任务编号拆分出 (前缀, 纯数字任务号),仅用于兜底展示。

    猪齿鱼敏捷项目的 issueNum 常见两种形态:
      1. 带前缀: 如 'prod-bug-213849' -> ('prod-bug', '213849')
      2. 纯数字: 如 '213849'          -> ('', '213849')
    注意: 这里的 '前缀' 是编号前缀(项目+租户短码),并非权威租户编码。
    权威租户编码应取 foundationFieldValue.pro_code1(见 _tenant_code)。
    """
    s = str(issue_num or "").strip()
    if not s:
        return "", ""
    if "-" in s:
        head, _, tail = s.rpartition("-")
        if head and tail.isdigit():
            return head, tail
    return "", s


def _tenant_code(it: dict) -> str:
    """真正的租户编码(与 raycast 插件一致,取自 foundationFieldValue.pro_code1)。

    work_list 列表接口的原始响应里带有 foundationFieldValue.pro_code1(如 'SRM-FLGE'),
    这才是猪齿鱼任务上可查到的'租户编码'。详情接口 issues/{id} 不返回该字段,
    需由调用方在列表阶段取得后带入。这里做多层兼容回退:
      1. foundationFieldValue.pro_code1 (权威,raycast 同款)
      2. 独立 organizationCode / tenantCode 字段
    """
    ffv = it.get("foundationFieldValue") or {}
    if isinstance(ffv, dict):
        pro_code1 = str(ffv.get("pro_code1") or "").strip()
        if pro_code1:
            return pro_code1
    independent = str(it.get("organizationCode") or it.get("tenantCode") or "").strip()
    return independent


def _proj_code(it: dict) -> str:
    return str(it.get("projectCode") or "").strip()


def _full_issue_num(it: dict) -> str:
    """返回用户在猪齿鱼页面上看到的人类可读完整任务编号(如 'prod-bug-213849')。

    work_list 返回的 issueNum 通常已是完整编号(含前缀),直接采用;
    若为纯数字则尝试用租户/项目编码拼接前缀兜底。
    """
    num = str(it.get("issueNum") or "").strip()
    if num and "-" in num:
        return num  # 已是完整编号(如 prod-bug-213849)
    org = _tenant_code(it)
    proj = _proj_code(it)
    pure = _split_issue_num(num)[1]
    prefix = "-".join(p for p in (org, proj) if p)
    if not prefix:
        return pure or num
    return f"{prefix}-{pure}" if pure else prefix


def _issue_brief(it: dict, project_id: str | None = None) -> dict:
    status = (it.get("statusVO") or {})
    itype = (it.get("issueTypeVO") or {})
    pri = (it.get("priorityVO") or {})
    creator = (it.get("createUser") or {}).get("name") or it.get("reporterName") or ""
    return {
        "issueId": str(it.get("issueId") or ""),
        "issueNum": str(it.get("issueNum") or ""),
        "fullIssueNum": _full_issue_num(it),
        "projectId": str(project_id or it.get("projectId") or ""),
        "tenantCode": _tenant_code(it),
        "projectCode": _proj_code(it),
        "summary": str(it.get("summary") or ""),
        "statusName": str(status.get("name") or ""),
        "typeCode": str(it.get("typeCode") or ""),
        "typeName": str(itype.get("name") or ""),
        "priority": str(pri.get("name") or ""),
        "creator": str(creator),
    }


def search_issues(keyword: str = "", size: int = 20, project_id: str | None = None,
                  assignee_ids: Optional[list] = None, status_ids: Optional[list] = None) -> list:
    """条件搜索工单(work_list)。支持 keyword(概要模糊) / assignee / status。"""
    pid = project_id or DEFAULT_PROJECT_ID
    path = f"/agile/v2/projects/{pid}/issues/work_list?page=0&size={size}"
    conditions: list[dict] = []
    if keyword and keyword.strip():
        conditions.append({
            "field": {"fieldCode": "content", "predefined": True, "fieldType": "input", "name": "概要"},
            "relationship": "AND", "operation": "LIKE", "value": {"valueStr": keyword.strip()},
        })
    if assignee_ids:
        conditions.append({
            "field": {"fieldCode": "assignee", "fieldType": "member", "predefined": True, "name": "经办人"},
            "relationship": "AND", "operation": "IN", "value": {"valueIdList": assignee_ids},
        })
    if status_ids:
        conditions.append({
            "field": {"fieldCode": "status", "fieldType": "multiple", "predefined": True, "name": "状态"},
            "relationship": "AND", "operation": "IN", "value": {"valueIdList": status_ids},
        })
    body = {"conditions": conditions, "treeFlag": True, "withSubIssues": False}
    data = _request("POST", path, json_body=body)
    return [_issue_brief(it, pid) for it in _list(data)]


def get_issue_detail(issue_id: str, project_id: str | None = None) -> dict:
    """工单详情(含附件列表;描述保留原始 HTML)。

    issue_id 为加密 id(base64,含 '=' 填充符),不能 URL 编码,否则服务端解密失败。

    租户编码(tenantCode)的权威来源是 work_list 列表接口的 foundationFieldValue.pro_code1,
    但本详情接口(issues/{id})不返回该字段。因此先尝试从详情响应自身取;
    取不到时,用详情返回的完整 issueNum 反查 work_list 回填,确保与列表/raycast 一致。
    """
    pid = project_id or DEFAULT_PROJECT_ID
    path = f"/agile/v1/projects/{pid}/issues/{issue_id}" \
           f"?organizationId={ORGANIZATION_ID}&instanceProjectId={pid}"
    data = _request("GET", path)
    if not isinstance(data, dict):
        raise ChoerodonError(f"工单详情响应格式异常: {data}")
    if data.get("failed"):
        raise ChoerodonError(f"工单详情查询失败: {data.get('message') or data.get('code')}")
    status = (data.get("statusVO") or {})
    itype = (data.get("issueTypeVO") or {})
    pri = (data.get("priorityVO") or {})
    creator = (data.get("createUser") or {}).get("name") or data.get("reporterName") or ""
    attachments = [
        {"fileName": str(a.get("fileName") or ""), "url": str(a.get("url") or "")}
        for a in (data.get("issueAttachmentVOList") or [])
    ]
    raw_subtasks = data.get("subIssueVOList")
    subtasks = [
        {
            "issueId": str(item.get("issueId") or ""),
            "issueNum": str(item.get("issueNum") or ""),
            "summary": str(item.get("summary") or ""),
            "typeCode": str(item.get("typeCode") or ""),
        }
        for item in raw_subtasks
        if isinstance(item, dict)
    ] if isinstance(raw_subtasks, list) else []
    tenant_code = _tenant_code(data)
    if not tenant_code:
        # 详情接口不返回 foundationFieldValue,用完整 issueNum 反查 work_list 回填
        issue_num = str(data.get("issueNum") or "")
        if issue_num:
            try:
                for it in search_issues(keyword=issue_num, size=20, project_id=pid):
                    if it.get("issueNum") == issue_num and it.get("tenantCode"):
                        tenant_code = it["tenantCode"]
                        break
            except Exception:
                pass
    return {
        "issueId": str(data.get("issueId") or issue_id),
        "issueNum": str(data.get("issueNum") or ""),
        "fullIssueNum": _full_issue_num(data),
        "projectId": str(pid),
        "tenantCode": tenant_code,
        "projectCode": _proj_code(data),
        "summary": str(data.get("summary") or ""),
        "statusName": str(status.get("name") or ""),
        "typeCode": str(data.get("typeCode") or ""),
        "typeName": str(itype.get("name") or ""),
        "priority": str(pri.get("name") or ""),
        "creator": str(creator),
        "parentIssueId": str(data.get("parentIssueId") or ""),
        "parentIssueNum": str(data.get("parentIssueNum") or ""),
        "description_html": str(data.get("description") or ""),
        "attachments": attachments,
        "subtasksAvailable": isinstance(raw_subtasks, list),
        "subtasks": subtasks,
    }


MARMOT_SUBTASK_TITLES = {
    "ADAPTOR": "埋点脚本管理",
    "SCRIPT_LIB": "独立脚本",
    "CODE_BLOCK": "Code Block",
    "QUERY_BLOCK": "Query Block",
    "API_PUBLISH": "Api 发布",
}


def _marmot_subtask_summary(artifact_type: str, unique_code: str) -> str:
    prefix = MARMOT_SUBTASK_TITLES.get(artifact_type)
    if not prefix:
        supported = ", ".join(MARMOT_SUBTASK_TITLES)
        raise ValueError(f"artifact_type 必须是以下 Marmot 类型之一：{supported}")
    code = str(unique_code or "").strip()
    if not code:
        raise ValueError("unique_code 不能为空")
    return f"{prefix}：{code}"


def _canonical_marmot_unique_code(tenant_code: str, artifact_type: str,
                                 artifact_code: str) -> tuple[str, str, str]:
    tenant = str(tenant_code or "").strip()
    code = str(artifact_code or "").strip()
    if not tenant or "|" in tenant:
        raise ValueError("tenant_code 不能为空且不能包含竖线")
    prefix = f"{tenant}|{artifact_type}|"
    if code.startswith(prefix):
        code = code[len(prefix):]
    elif "|" in code:
        raise ValueError(
            f"artifact_code 含有不匹配的租户/类型前缀；期望前缀 {prefix}"
        )
    if not code:
        raise ValueError("artifact_code 不能为空")
    return prefix + code, code, tenant


def _single_match(items: list, predicate, label: str) -> dict:
    matches = [item for item in items if isinstance(item, dict) and predicate(item)]
    if len(matches) != 1:
        raise ChoerodonError(f"{label}匹配数为 {len(matches)}，无法安全创建子任务")
    return matches[0]


def _marmot_subtask_create_values(project_id: str, issue_type_id: str,
                                  artifact_type: str, unique_code: str) -> list[dict]:
    fields_data = _request(
        "POST",
        f"/agile/v1/projects/{project_id}/field_value/list?organizationId={ORGANIZATION_ID}",
        json_body={
            "schemeCode": "agile_issue",
            "issueTypeId": issue_type_id,
            "pageCode": "agile_issue_create",
        },
    )
    fields = _list(fields_data)
    marmot_type_field = _single_match(
        fields, lambda item: item.get("fieldCode") == "pro_004_1", "Marmot 子类型字段"
    )
    unique_code_field = _single_match(
        fields, lambda item: item.get("fieldCode") == "pro_005", "Marmot 唯一编码字段"
    )
    marmot_field_id = str(marmot_type_field.get("fieldId") or "")
    if not marmot_field_id or not unique_code_field.get("fieldId"):
        raise ChoerodonError("Marmot 子任务字段缺少 fieldId，未创建任务")

    options_data = _request(
        "GET",
        f"/agile/v1/projects/{project_id}/field_value/{marmot_field_id}/options"
        f"?searchValue=&page=0&size=50&organizationId={ORGANIZATION_ID}&enabled=true",
    )
    options = _list(options_data)
    subtype = _single_match(
        options,
        lambda item: item.get("code") == artifact_type,
        f"Marmot 子类型 {artifact_type}",
    )
    subtype_id = str(subtype.get("id") or "")
    if not subtype_id:
        raise ChoerodonError(f"Marmot 子类型 {artifact_type} 缺少选项 id，未创建任务")
    return [
        {
            "fieldType": "single",
            "value": subtype_id,
            "fieldId": marmot_field_id,
            "fieldCode": "pro_marmot_type",
        },
        {
            "fieldType": "input",
            "value": unique_code,
            "fieldId": unique_code_field["fieldId"],
            "fieldCode": "pro_seeddata_unique_code",
        },
    ]


def ensure_marmot_subtask(requirement_num: str, tenant_code: str, artifact_type: str,
                          artifact_code: str, description: str = "") -> dict:
    """确保当前需求下存在对应的 Marmot 子任务；查重后仅在缺失时创建。

    requirement_num 必须是本次变更新增的完整需求编号；不会从脚本历史描述提取需求号。
    子任务唯一编码统一为 tenant_code|artifact_type|artifact_code；标题和自定义字段共用该完整编码。
    """
    requirement = str(requirement_num or "").strip()
    route = _resolve_issue_project(requirement)
    project_id = route["projectId"]
    lookup = list_issue_search(requirement, size=20, project_id=project_id)
    normalized_num = route["issueNum"].casefold()
    candidates = [
        item for item in lookup.get("items", [])
        if str(item.get("fullIssueNum") or item.get("issueNum") or "").casefold() == normalized_num
    ]
    if len(candidates) != 1:
        raise ChoerodonError(
            f"需求 {requirement} 精确匹配数为 {len(candidates)}，未创建子任务"
        )
    parent_brief = candidates[0]
    parent = get_issue_detail(parent_brief["issueId"], project_id)
    if parent.get("typeCode") != "story":
        raise ChoerodonError(f"{requirement} 不是需求故事（typeCode={parent.get('typeCode') or '未知'}），未创建子任务")
    if parent.get("fullIssueNum", "").casefold() != normalized_num:
        raise ChoerodonError(f"需求详情编号与输入 {requirement} 不一致，未创建子任务")
    if not parent.get("subtasksAvailable"):
        raise ChoerodonError("猪齿鱼详情未返回子任务列表，无法完成查重；未创建子任务")

    unique_code, bare_code, tenant = _canonical_marmot_unique_code(
        tenant_code, artifact_type, artifact_code
    )
    summary = _marmot_subtask_summary(artifact_type, unique_code)
    legacy_summary = _marmot_subtask_summary(artifact_type, bare_code)
    matching_children = [
        item for item in parent.get("subtasks", [])
        if item.get("summary") in {summary, legacy_summary}
    ]
    if len(matching_children) > 1:
        return {
            "ok": True,
            "state": "duplicate_matches",
            "requirementNum": requirement,
            "summary": summary,
            "matches": matching_children,
            "note": "父需求下已有多条同标题子任务；未新增，请人工核对。",
        }
    if matching_children:
        child = matching_children[0]
        is_canonical = child.get("summary") == summary
        return {
            "ok": True,
            "state": "already_exists" if is_canonical else "format_mismatch",
            "requirementNum": requirement,
            "parentIssueNum": parent["fullIssueNum"],
            "issueId": child["issueId"],
            "issueNum": child["issueNum"],
            "summary": child.get("summary") or "",
            "expectedSummary": summary,
            "uniqueCode": unique_code,
            "note": (
                "对应子任务已存在，未重复创建。"
                if is_canonical else "发现缺少租户/类型前缀的旧格式子任务；未重复创建，请修正该任务后再继续。"
            ),
        }

    issue_types = _list(_request(
        "GET",
        f"/agile/v1/projects/{project_id}/schemes/query_issue_types_with_sm_id"
        "?apply_type=agile&only_enabled=true",
    ))
    marmot_issue_type = _single_match(
        issue_types,
        lambda item: item.get("name") == "Marmot" and item.get("typeCode") == "sub_task",
        "Marmot 工作项类型",
    )
    issue_type_id = str(marmot_issue_type.get("id") or "")
    if not issue_type_id:
        raise ChoerodonError("Marmot 工作项类型缺少 id，未创建任务")

    priorities = _list(_request(
        "GET", f"/agile/v1/projects/{project_id}/priority/list_by_org"
    ))
    priority = _single_match(priorities, lambda item: item.get("name") == "中", "默认优先级“中”")
    priority_id = str(priority.get("id") or "")
    if not priority_id:
        raise ChoerodonError("默认优先级“中”缺少 id，未创建任务")
    field_values = _marmot_subtask_create_values(
        project_id, issue_type_id, artifact_type, unique_code
    )

    plain_description = str(description or "").strip()
    if not plain_description:
        plain_description = f"{requirement}\n{summary}"
    else:
        if requirement not in plain_description:
            plain_description = f"{plain_description}\n{requirement}"
        if summary not in plain_description:
            plain_description = f"{plain_description}\n{summary}"
    description_html = "".join(
        f"<p>{escape(line)}</p>" for line in plain_description.splitlines() if line.strip()
    )
    create_body = {
        "issueTypeId": issue_type_id,
        "summary": summary,
        "description": description_html,
        "priorityId": priority_id,
        "tag": [],
        "productIds": [],
        "typeCode": "sub_task",
        "priorityCode": f"priority-{priority_id}",
        "parentIssueId": parent["issueId"],
        "programId": project_id,
        "projectId": project_id,
        "componentIssueRelVOList": [],
        "featureVO": {},
        "wsjfVO": {},
        "versionIssueRelVOList": [],
        "sprintId": 0,
        "epicId": 0,
        "piId": 0,
        "relateIssueId": 0,
        "labelIssueRelVOList": [],
    }
    try:
        created = _request(
            "POST",
            f"/agile/v1/projects/{project_id}/issues?applyType=agile",
            json_body=create_body,
            retry_401=False,
        )
    except ChoerodonError as e:
        raise ChoerodonError(
            f"创建请求结果可能不确定；先按父需求和标题 {summary} 回读核实，不要重试：{e}"
        ) from e
    if not isinstance(created, dict) or not created.get("issueId") or not created.get("issueNum"):
        raise ChoerodonError("创建接口未返回 issueId/issueNum；结果不确定，请先回读父需求，不要重试")
    child_id = str(created["issueId"])
    child_num = str(created["issueNum"])
    try:
        _request(
            "POST",
            f"/agile/v1/projects/{project_id}/field_value/{child_id}"
            f"?organizationId={ORGANIZATION_ID}&schemeCode=agile_issue",
            json_body=field_values,
            retry_401=False,
        )
    except ChoerodonError as e:
        raise ChoerodonError(
            f"子任务 {child_num} 已创建，但 Marmot 类型/唯一编码字段保存失败：{e}；"
            "请先回读任务核实，不要直接重试"
        ) from e

    try:
        readback = get_issue_detail(child_id, project_id)
    except ChoerodonError as e:
        raise ChoerodonError(
            f"子任务 {child_num} 已创建，但详情回读失败；请先核实，不要重试：{e}"
        ) from e
    readback_description = readback.get("description_html") or ""
    if (
        readback.get("summary") != summary
        or readback.get("parentIssueId") != parent["issueId"]
        or summary not in readback_description
    ):
        raise ChoerodonError(
            f"子任务 {child_num} 已创建但回读未确认父子关系、完整编码标题或描述；请先核实，不要重试"
        )
    try:
        parent_after = get_issue_detail(parent["issueId"], project_id)
    except ChoerodonError as e:
        raise ChoerodonError(
            f"子任务 {child_num} 已创建，但父需求关联回读失败；请先核实，不要重试：{e}"
        ) from e
    if not parent_after.get("subtasksAvailable"):
        raise ChoerodonError(
            f"子任务 {child_num} 已创建但父需求回读未返回子任务列表；请先核实，不要重试"
        )
    readback_matches = [
        item for item in parent_after.get("subtasks", []) if item.get("summary") == summary
    ]
    if len(readback_matches) != 1 or readback_matches[0].get("issueId") != child_id:
        raise ChoerodonError(
            f"子任务 {child_num} 已创建但父需求关联回读不唯一；请先核实，不要重试"
        )
    return {
        "ok": True,
        "state": "created",
        "requirementNum": requirement,
        "tenantCode": tenant,
        "artifactType": artifact_type,
        "artifactCode": bare_code,
        "parentIssueNum": parent["fullIssueNum"],
        "issueId": child_id,
        "issueNum": child_num,
        "summary": summary,
        "uniqueCode": str(unique_code).strip(),
        "note": "已创建 Marmot 子任务并回读确认父子关系。",
    }


def search_users(name: str, size: int = 50, project_id: str | None = None) -> list:
    """按姓名模糊搜索项目成员(返回加密 id / 真实名 / 登录名)。"""
    pid = project_id or DEFAULT_PROJECT_ID
    path = f"/agile/v1/projects/{pid}/issues/users?param={requests.utils.quote(name)}&page=0&size={size}"
    data = _request("POST", path)
    return [
        {
            "id": str(u.get("id") or ""),
            "realName": str(u.get("realName") or ""),
            "loginName": str(u.get("loginName") or ""),
        }
        for u in _list(data)
    ]


def get_status_map(project_id: str | None = None) -> dict:
    """状态名 -> 加密 id 映射。"""
    pid = project_id or DEFAULT_PROJECT_ID
    path = f"/agile/v1/projects/{pid}/schemes/query_status_by_project_id?apply_type=agile"
    data = _request("GET", path)
    lst = _list(data)
    return {str(it.get("name") or ""): str(it.get("id") or "") for it in lst if it.get("name") and it.get("id")}


def search_tasks_by_person(name: str, size: int = 50, project_id: str | None = None) -> list:
    """按经办人姓名搜索任务:先按姓名查成员,再用其 id 过滤任务。"""
    users = search_users(name, size, project_id)
    if not users:
        return []
    return search_issues(size=size, project_id=project_id,
                         assignee_ids=[u["id"] for u in users])


def _project_brief(project: dict) -> dict:
    """将项目列表响应收敛为稳定的 MCP 输出。"""
    project_id = str(project.get("id") or project.get("projectId") or "")
    return {
        "projectId": project_id,
        "name": str(project.get("name") or project.get("projectName") or ""),
        "code": str(project.get("code") or project.get("projectCode") or ""),
        "organizationId": str(project.get("organizationId") or ORGANIZATION_ID),
        "category": str(project.get("category") or ""),
        "enabled": bool(project.get("enabled", True)),
        "projectStatus": str(project.get("projectStatus") or ""),
        "starFlag": bool(project.get("starFlag", False)),
        "isDefault": project_id == str(DEFAULT_PROJECT_ID),
    }


def _fetch_accessible_projects() -> list[dict]:
    """读取完整的账号项目目录；分页未完成时不提供可用于路由的目录。"""
    current_user = _request("GET", "/iam/choerodon/v1/users/self")
    if not isinstance(current_user, dict) or not current_user.get("id"):
        raise ChoerodonError("无法获取当前猪齿鱼用户 id，不能查询可访问项目")

    user_id = str(current_user["id"])
    path = (
        f"/cbase/choerodon/v1/organizations/{ORGANIZATION_ID}"
        f"/users/{user_id}/projects/paging"
    )
    page_size = 200
    projects: list[dict] = []
    page = 0
    # 防止异常分页响应造成无限请求；20 页已覆盖 4000 个可访问项目。
    while page < 20:
        data = _request(
            "POST",
            path,
            params={"page": page, "size": page_size, "params": ""},
            json_body={},
        )
        batch = _list(data)
        projects.extend(_project_brief(project) for project in batch)

        total = None
        if isinstance(data, dict):
            try:
                total = int(data.get("totalElements"))
            except (TypeError, ValueError):
                total = None
        if not batch or len(batch) < page_size or (total is not None and len(projects) >= total):
            if total is not None and len(projects) < total:
                raise ChoerodonError("猪齿鱼项目目录分页提前结束，不能确认完整的可访问项目")
            break
        page += 1
    else:
        raise ChoerodonError("猪齿鱼项目目录超过 20 页上限，未完成项目定位")

    # 某些项目列表可能因角色合并重复，按 projectId 稳定去重。
    unique_projects: list[dict] = []
    seen: set[str] = set()
    for project in projects:
        project_id = project["projectId"]
        if not project_id or project_id in seen:
            continue
        seen.add(project_id)
        unique_projects.append(project)
    return unique_projects


def _project_cache_key() -> tuple[str, str, str]:
    return BASE_URL, str(ORGANIZATION_ID), config.CHOERODON_USERNAME


def _cached_projects() -> list[dict] | None:
    cached = _PROJECT_CACHE.get(_project_cache_key())
    if cached and time.monotonic() < cached[0]:
        return cached[1]
    return None


def _accessible_projects(refresh: bool = False) -> list[dict]:
    cached = None if refresh else _cached_projects()
    if cached is not None:
        return cached
    projects = _fetch_accessible_projects()
    _PROJECT_CACHE[_project_cache_key()] = (time.monotonic() + PROJECT_CACHE_TTL, projects)
    return projects


def _parse_issue_number(value: str) -> tuple[str, str] | None:
    # 从最后一个连字符拆分，保留 prod-bug、H-SAAS 等多段项目编码。
    match = re.fullmatch(r"([A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*)-([0-9]+)", value.strip())
    return (match[1], match[2]) if match else None


def _issue_project_matches(prefix: str, projects: list[dict]) -> tuple[list[dict], bool]:
    code = prefix.casefold()
    matches = [project for project in projects if project["code"].casefold() == code]
    # 真实编码优先；只有不存在 sass 项目时才启用明确列出的兼容别名。
    if matches or code not in ISSUE_PREFIX_ALIASES:
        return matches, False
    alias = ISSUE_PREFIX_ALIASES[code]
    return [project for project in projects if project["code"].casefold() == alias], True


def _resolve_issue_project(issue_num: str, project_id: str | None = None) -> dict:
    parsed = _parse_issue_number(issue_num)
    if parsed is None:
        raise ValueError("任务编号必须是完整编号，例如 prod-bug-213849 或 H-SAAS-4900")
    prefix, number = parsed
    was_cached = _cached_projects() is not None
    matches, alias_applied = _issue_project_matches(prefix, _accessible_projects())
    if not matches and was_cached:
        # 新项目或编码变更时只刷新一次，不逐个项目检索任务。
        matches, alias_applied = _issue_project_matches(prefix, _accessible_projects(refresh=True))
    if not matches:
        raise ValueError(f"任务前缀 {prefix!r} 未匹配当前账号可访问的项目；未查询默认项目，请核对编号或项目权限")
    if project_id:
        selected = [project for project in matches if project["projectId"] == str(project_id)]
        if not selected:
            candidates = ", ".join(f"{project['name']} ({project['projectId']})" for project in matches)
            raise ValueError(f"任务编号 {issue_num!r} 与指定 project_id={project_id} 冲突；编号对应 {candidates}")
        matches = selected
    if len(matches) != 1:
        candidates = ", ".join(f"{project['name']} ({project['projectId']})" for project in matches)
        raise ValueError(f"任务前缀 {prefix!r} 对应多个可访问项目：{candidates}；请明确 project_id")
    project = matches[0]
    if not project["enabled"]:
        raise ValueError(f"任务前缀 {prefix!r} 对应项目 {project['name']} 已停用；未查询任务")
    result = {
        "projectId": project["projectId"],
        "projectName": project["name"],
        "projectCode": project["code"],
        "inputIssueNum": issue_num.strip(),
        "issueNum": f"{project['code']}-{number}",
        "matchedBy": "project_code_alias" if alias_applied else "project_code",
    }
    if alias_applied:
        result["warning"] = f"任务前缀 {prefix} 已按兼容别名纠正为 {project['code']}"
    return result


def list_projects(keyword: str = "", size: int = 100) -> dict:
    """实时列出可访问项目；支持 ID、名称、编码和完整任务编号。"""
    try:
        result_size = max(1, min(int(size), 200))
    except (TypeError, ValueError) as e:
        raise ChoerodonError(f"项目列表 size 必须是整数: {size}") from e
    # 显式项目发现始终实时读取，同时更新自动编号路由的短时目录缓存。
    unique_projects = _accessible_projects(refresh=True)

    query = (keyword or "").strip().casefold()
    parsed = _parse_issue_number(query)
    matched = unique_projects
    if parsed:
        matched, _ = _issue_project_matches(parsed[0], unique_projects)
    elif query:
        matched = [
            project for project in unique_projects
            if any(
                query in str(project[field]).casefold()
                for field in ("projectId", "name", "code")
            )
        ]

        def match_rank(project: dict) -> tuple[int, str, str]:
            values = [str(project[field]).casefold() for field in ("projectId", "name", "code")]
            if query in values:
                rank = 0
            elif any(value.startswith(query) for value in values):
                rank = 1
            else:
                rank = 2
            return rank, project["name"].casefold(), project["projectId"]

        matched = sorted(matched, key=match_rank)

    return {
        "total": len(matched),
        "accessibleTotal": len(unique_projects),
        "defaultProjectId": str(DEFAULT_PROJECT_ID),
        "items": matched[:result_size],
    }


def list_attachments(issue_id: str, project_id: str | None = None) -> list:
    """工单附件列表。"""
    detail = get_issue_detail(issue_id, project_id)
    return detail["attachments"]


def download_attachment(file_url: str) -> dict:
    """通过 hfle redirect-url 获取签名下载地址(返回 302 目标 URL 与文件名)。"""
    def request_redirect(token: str):
        path = (
            f"/hfle/v1/files/redirect-url?bucketName=private&access_token={token}"
            f"&url={requests.utils.quote(file_url)}"
        )
        return requests.get(
            f"{BASE_URL}{path}",
            headers=_headers(token), allow_redirects=False, timeout=30,
        )

    token = get_access_token()
    resp = request_redirect(token)
    if resp.status_code == 401:
        _clear_token_cache()
        token = get_access_token()
        resp = request_redirect(token)
        if resp.status_code == 401:
            _clear_token_cache()
    if resp.status_code not in (200, 301, 302):
        raise ChoerodonError(f"附件 redirect 失败 {resp.status_code}")
    # 显式分支，避免原三元表达式的运算符优先级歧义：
    #   - 302：跳转地址在 Location 头
    #   - 200：目标地址可能在 JSON 体 url 字段（也可能带 Location 头）
    # 优先级 bug 修复：此前 `A or B if cond else C` 实际被解析为 `(A or B) if cond else C`，
    # 当 status=200 且无 Location 且响应体无 url 键时，resp.json().get 会因键缺失/非 dict 触发异常。
    if resp.status_code in (301, 302):
        target = resp.headers.get("Location")
    else:  # 200
        target = resp.headers.get("Location")
        if not target:
            try:
                body = resp.json()
            except ValueError:
                raise ChoerodonError("附件 redirect 成功但响应体非 JSON，且无 Location 头")
            target = body.get("url") if isinstance(body, dict) else None
    if isinstance(target, dict):
        target = target.get("url")
    if not target:
        raise ChoerodonError("附件 redirect 未返回可用下载地址（无 Location 头、无 url 字段）")
    return {"signed_url": target, "original_url": file_url}


# ---------------------------------------------------------------------------
# 评论能力(移植自 pg-choerodon add-comment,真实 API)
# ---------------------------------------------------------------------------

_HTML_ESCAPE = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}


def _esc(s: str) -> str:
    return "".join(_HTML_ESCAPE.get(ch, ch) for ch in s)


def _inline_md(s: str) -> str:
    """行内 Markdown 转 HTML：`code`、**加粗**、*斜体*。先转义 HTML，再做标记替换。"""
    s = _esc(s)
    s = s.replace("`", "\x00code\x00")
    import re as _re
    # **加粗**
    s = _re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    # *斜体*
    s = _re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", s)
    s = s.replace("\x00code\x00", "`")
    # 行内代码（转义后的反引号不可再用 _re.sub 处理，改用占位循环）
    if "`" in s:
        parts = s.split("`")
        out = []
        for i, p in enumerate(parts):
            out.append(f"<code>{p}</code>" if i % 2 == 1 else p)
        s = "".join(out)
    return s


def _split_table_row(line: str) -> list[str] | None:
    """拆分 Markdown 管道表格的一行，支持反斜杠转义和代码 span 内的管道符。"""
    raw = line.strip()
    if "|" not in raw:
        return None
    if raw.startswith("|"):
        raw = raw[1:]
    if raw.endswith("|") and not raw.endswith("\\|"):
        raw = raw[:-1]

    cells: list[str] = []
    current: list[str] = []
    escaped = False
    in_code = False
    for ch in raw:
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "`":
            current.append(ch)
            in_code = not in_code
        elif ch == "|" and not in_code:
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if escaped:
        current.append("\\")
    cells.append("".join(current).strip())
    return cells


def _is_table_separator(cells: list[str] | None) -> bool:
    if not cells:
        return False
    return all(bool(re.fullmatch(r":?-{3,}:?", cell.replace(" ", ""))) for cell in cells)


def _table_start(lines: list[str], index: int) -> tuple[list[str], list[str]] | None:
    """返回表头和分隔线；普通含管道的段落不会被当成表格。"""
    if index + 1 >= len(lines):
        return None
    header = _split_table_row(lines[index])
    separator = _split_table_row(lines[index + 1])
    if not header or not separator or len(header) != len(separator):
        return None
    if not _is_table_separator(separator):
        return None
    return header, separator


def _md_to_html(text: str) -> str:
    """将 Markdown 文本渲染为 HTML（纯标准库），供猪齿鱼评论区展示。

    支持：标题 #/##/###、代码块 ```、无序/有序列表、引用 >、表格、段落、加粗/斜体/行内代码。
    评论只接受规范 Markdown，不接受原始 HTML，避免编辑器混合解析导致样式异常。

    猪齿鱼评论区是富文本容器：表格会渲染为带边框的 <table>，但为稳妥展示，
    结构化内容优先用「加粗段落 + 无序/有序列表」，少用表格/多级标题/引用。
    """
    import re as _re
    lines = (text or "").splitlines()
    if not text or not text.strip():
        raise ChoerodonError("评论内容不能为空")

    if _re.search(r"<\/?[A-Za-z][^>]*>|<!--[\s\S]*?-->", text):
        raise ChoerodonError("评论必须使用 Markdown，不能直接传入 HTML 标签")
    if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in text):
        raise ChoerodonError("评论 Markdown 含有不可见控制字符")

    # 只校验本渲染器支持的 Markdown 结构，避免未闭合代码块或散乱文本进入评论区。
    has_markdown = False
    in_fence = False
    for line_no, raw_line in enumerate(lines, 1):
        stripped_line = raw_line.strip()
        if in_fence:
            if stripped_line == "```":
                in_fence = False
            continue
        if stripped_line.startswith("```"):
            if not _re.fullmatch(r"```[A-Za-z0-9_+.-]*", stripped_line):
                raise ChoerodonError(f"第 {line_no} 行代码块标记不规范")
            in_fence = True
            has_markdown = True
            continue
        if _table_start(lines, line_no - 1):
            has_markdown = True
        if stripped_line.startswith("#"):
            if not _re.match(r"^#{1,3}\s+\S", stripped_line):
                raise ChoerodonError(f"第 {line_no} 行标题格式不规范，应使用 '# 标题'")
            has_markdown = True
        if _re.match(r"^[-*+]\s+\S", stripped_line) or _re.match(r"^\d+[.)]\s+\S", stripped_line):
            has_markdown = True
        if stripped_line.startswith(">"):
            has_markdown = True
        if _re.search(r"\*\*[^*\n]+\*\*|(?<!\*)\*[^*\n]+\*(?!\*)|`[^`\n]+`", raw_line):
            has_markdown = True
    if in_fence:
        raise ChoerodonError("评论 Markdown 代码块未闭合")
    if not has_markdown:
        raise ChoerodonError("评论必须使用规范 Markdown（至少包含标题、列表、引用、代码块或强调/行内代码）")

    html: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].rstrip()
        stripped = line.strip()
        # 代码块
        if stripped.startswith("```"):
            opening = _re.fullmatch(r"```([A-Za-z0-9_+.-]*)", stripped)
            language = opening.group(1) if opening else ""
            i += 1
            code_lines: list[str] = []
            while i < n and lines[i].strip() != "```":
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1  # 跳过结束 ```
            class_attr = f' class="language-{language}"' if language else ""
            html.append(f"<pre><code{class_attr}>" + _esc("\n".join(code_lines)) + "</code></pre>")
            continue
        # 标题
        m = _re.match(r"^(#{1,3})\s+(.*)$", stripped)
        if m:
            lvl = len(m.group(1))
            html.append(f"<h{lvl}>{_inline_md(m.group(2))}</h{lvl}>")
            i += 1
            continue
        # 引用块（连续 > 行合并为 blockquote）
        if stripped.startswith(">"):
            quote_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                quote_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            body = "<br/>".join(_inline_md(q) for q in quote_lines if q)
            html.append(f"<blockquote>{body}</blockquote>")
            continue
        # 无序列表（连续 - / * 项）
        if _re.match(r"^\s*[-*+]\s+", line):
            items: list[str] = []
            while i < n and _re.match(r"^\s*[-*+]\s+", lines[i]):
                item_text = _re.sub(r"^\s*[-*+]\s+", "", lines[i].strip())
                items.append("<li>" + _inline_md(item_text) + "</li>")
                i += 1
            html.append("<ul>" + "".join(items) + "</ul>")
            continue
        # 有序列表（连续 数字. 项）
        if _re.match(r"^\s*\d+[.)]\s+", line):
            items = []
            while i < n and _re.match(r"^\s*\d+[.)]\s+", lines[i]):
                item_text = _re.sub(r"^\s*\d+[.)]\s+", "", lines[i].strip())
                items.append("<li>" + _inline_md(item_text) + "</li>")
                i += 1
            html.append("<ol>" + "".join(items) + "</ol>")
            continue
        # Markdown 管道表格
        table = _table_start(lines, i)
        if table:
            headers, separators = table
            alignments: list[str | None] = []
            for separator in separators:
                compact = separator.replace(" ", "")
                if compact.startswith(":") and compact.endswith(":"):
                    alignments.append("center")
                elif compact.startswith(":"):
                    alignments.append("left")
                elif compact.endswith(":"):
                    alignments.append("right")
                else:
                    alignments.append(None)

            def render_cell(tag: str, value: str, align: str | None) -> str:
                align_attr = f' align="{align}"' if align else ""
                return f"<{tag}{align_attr}>{_inline_md(value)}</{tag}>"

            header_html = "".join(
                render_cell("th", value, alignments[col])
                for col, value in enumerate(headers)
            )
            rows_html: list[str] = []
            i += 2
            while i < n:
                row = _split_table_row(lines[i])
                if not row or len(row) != len(headers):
                    break
                rows_html.append(
                    "<tr>" + "".join(
                        render_cell("td", value, alignments[col])
                        for col, value in enumerate(row)
                    ) + "</tr>"
                )
                i += 1
            html.append(
                '<table border="1" cellspacing="0" cellpadding="4" '
                'style="border-collapse:collapse;width:100%">'
                "<thead><tr>" + header_html + "</tr></thead>"
                "<tbody>" + "".join(rows_html) + "</tbody></table>"
            )
            continue
        # 空行
        if not stripped:
            i += 1
            continue
        # 普通段落
        html.append(f"<p>{_inline_md(stripped)}</p>")
        i += 1
    return "\n".join(html)


def _to_html_comment(text: str) -> str:
    """将规范 Markdown 评论转为 HTML；原始 HTML/纯文本会被拒绝。"""
    t = (text or "").strip()
    if not t:
        raise ChoerodonError("评论内容不能为空")
    return _md_to_html(t)


def preview_issue_comment(comment: str) -> dict:
    """离线预览实际提交给猪齿鱼的完整 HTML 正文。"""
    return {"markdown": comment, "commentText": _to_html_comment(comment)}


def list_issue_comments(issue_id: str, size: int = 100, project_id: str | None = None) -> dict:
    """查询猪齿鱼任务的评论列表(按时间倒序,最近在前)。

    issue_id 为加密 id(与 query_issue 一致)。
    """
    pid = project_id or DEFAULT_PROJECT_ID
    path = f"/agile/v1/projects/{pid}/issue_comment/issue/{issue_id}/page" \
           f"?organizationId=0&page=0&size={max(1, min(int(size), 200))}"
    data = _request("GET", path)
    comments = [
        {
            "commentId": str(c.get("commentId") or ""),
            "author": str(c.get("userRealName") or c.get("userName") or ""),
            "loginName": str(c.get("userLoginName") or ""),
            "content": str(c.get("commentText") or c.get("htmlContent") or ""),
            "objectVersionNumber": c.get("objectVersionNumber"),
            "updatedAt": str(c.get("lastUpdateDate") or ""),
        }
        for c in _list(data)
    ]
    return {"total": len(comments), "comments": comments}


def create_issue_comment(issue_id: str, comment: str, project_id: str | None = None) -> dict:
    """为猪齿鱼任务新增评论(写操作)。

    issue_id 为加密 id；comment 必须是规范 Markdown，工具会统一渲染为 HTML。
    不接受纯文本、原始 HTML 或混合格式。
    对应 API: POST /agile/v1/projects/{pid}/issue_comment,body={issueId, commentText}。
    """
    pid = project_id or DEFAULT_PROJECT_ID
    html_content = _to_html_comment(comment)
    # 写操作:先校验目标任务存在,避免误写
    detail = get_issue_detail(issue_id, pid)
    if not detail or not detail.get("issueId"):
        raise ChoerodonError(f"任务不存在或无法访问: {issue_id}")
    body = {"issueId": issue_id, "commentText": html_content}
    result = _request("POST", f"/agile/v1/projects/{pid}/issue_comment", json_body=body) or {}
    comment_id = str(result.get("commentId") or "")
    return {
        "ok": True,
        "commentId": comment_id,
        "issueId": issue_id,
        "issueNum": detail.get("issueNum", ""),
        "summary": detail.get("summary", ""),
        "commentText": html_content,
        "note": "评论已写入猪齿鱼。",
    }


def _comment_in_issue(issue_id: str, comment_id: str, project_id: str) -> dict:
    """只允许操作能在目标任务评论列表中精确找到的评论。"""
    if not issue_id or not comment_id:
        raise ChoerodonError("issue_id 和 comment_id 不能为空")
    comments = list_issue_comments(issue_id, size=200, project_id=project_id)["comments"]
    matches = [item for item in comments if item["commentId"] == comment_id]
    if len(matches) != 1:
        raise ChoerodonError("目标评论不在该任务的当前评论列表中；未执行写入")
    return matches[0]


def update_issue_comment(issue_id: str, comment_id: str, object_version_number: int,
                         comment: str, project_id: str | None = None) -> dict:
    """以当前版本编辑本人评论；正文沿用新增评论的 Markdown 渲染规则。"""
    pid = project_id or DEFAULT_PROJECT_ID
    html_content = _to_html_comment(comment)
    current = _comment_in_issue(issue_id, comment_id, pid)
    try:
        expected_version = int(object_version_number)
        actual_version = int(current["objectVersionNumber"])
    except (TypeError, ValueError) as e:
        raise ChoerodonError("评论版本缺失或无效；请重新读取评论") from e
    if expected_version != actual_version:
        raise ChoerodonError("评论版本已变化；请重新读取并核对目标及正文")
    body = {
        "commentId": comment_id,
        "objectVersionNumber": expected_version,
        "commentText": html_content,
    }
    _request("POST", f"/agile/v1/projects/{pid}/issue_comment/self/update", json_body=body)
    return {
        "ok": True, "commentId": comment_id, "issueId": issue_id,
        "commentText": html_content, "note": "评论编辑请求已提交；请回读确认最终正文。",
    }


def delete_issue_comment(issue_id: str, comment_id: str, object_version_number: int,
                         project_id: str | None = None) -> dict:
    """删除目标任务中精确定位的本人评论。"""
    pid = project_id or DEFAULT_PROJECT_ID
    current = _comment_in_issue(issue_id, comment_id, pid)
    try:
        expected_version = int(object_version_number)
        actual_version = int(current["objectVersionNumber"])
    except (TypeError, ValueError) as e:
        raise ChoerodonError("评论版本缺失或无效；请重新读取评论") from e
    if expected_version != actual_version:
        raise ChoerodonError("评论版本已变化；请重新读取并确认删除目标")
    encoded_id = quote(comment_id, safe="")
    _request("DELETE", f"/agile/v1/projects/{pid}/issue_comment/self/{encoded_id}")
    return {
        "ok": True, "commentId": comment_id, "issueId": issue_id,
        "note": "评论删除请求已提交；请回读确认。",
    }


# 工具名 -> 处理函数映射(供 server.py 调用,返回 dict)
CHOERODON_DISPATCH = {
    "list_projects": list_projects,
    "query_issue": lambda issue_id, project_id=None: get_issue_detail(issue_id, project_id),
    "list_issue": lambda keyword="", size=20, project_id=None,
                  assignee=None, status=None: list_issue_search(keyword, size, project_id, assignee, status),
    "search_users": search_users,
    "get_status_map": get_status_map,
    "search_tasks_by_person": search_tasks_by_person,
    "list_attachments": list_attachments,
    "download_attachment": download_attachment,
    "list_comments": lambda issue_id, size=100, project_id=None: list_issue_comments(issue_id, size, project_id),
    "preview_comment": preview_issue_comment,
    "ensure_marmot_subtask": ensure_marmot_subtask,
    "create_comment": lambda issue_id, comment, project_id=None: create_issue_comment(issue_id, comment, project_id),
    "update_comment": lambda issue_id, comment_id, object_version_number, comment, project_id=None:
        update_issue_comment(issue_id, comment_id, object_version_number, comment, project_id),
    "delete_comment": lambda issue_id, comment_id, object_version_number, project_id=None:
        delete_issue_comment(issue_id, comment_id, object_version_number, project_id),
}


def list_issue_search(keyword: str = "", size: int = 20, project_id: str | None = None,
                      assignee: str = "", status: str = "") -> dict:
    """完整编号先按真实项目编码路由并精确匹配；其它查询保留原有过滤语义。"""
    resolution = _resolve_issue_project(keyword, project_id) if _parse_issue_number(keyword) else None
    if resolution:
        project_id = resolution["projectId"]
        keyword = resolution["issueNum"]

    def result(items: list) -> dict:
        output = {"total": len(items), "items": items}
        if resolution:
            output["projectId"] = project_id
            output["resolution"] = resolution
        return output

    assignee_ids = None
    if assignee:
        users = search_users(assignee, project_id=project_id)
        if not users:
            return result([])
        assignee_ids = [u["id"] for u in users]
    status_ids = None
    if status:
        smap = get_status_map(project_id)
        sid = smap.get(status)
        if not sid:
            return result([])
        status_ids = [sid]
    items = search_issues(keyword=keyword, size=size, project_id=project_id,
                          assignee_ids=assignee_ids, status_ids=status_ids)
    if resolution:
        number = keyword.rpartition("-")[2]
        items = [item for item in items if any(
            str(item.get(field) or "").casefold() == keyword.casefold()
            for field in ("issueNum", "fullIssueNum")
        ) or str(item.get("issueNum") or "") == number]
        for item in items:
            item["fullIssueNum"] = keyword
    return result(items)
