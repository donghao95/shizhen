"""System endpoints: LAN access info, folder picker, client debug-log export."""
from __future__ import annotations

import io
import ipaddress
import os
import socket

from fastapi import APIRouter, HTTPException, Request, Response

from ..internals.fnos_access import AuthorizationUnavailable, readable_shared_folders
from ..internals.store_access import check_folders
from ..models import DebugExportRequest, DebugExportResult, FolderListing, FolderPermissionRequest
from .deps import get_service

router = APIRouter(prefix="/api")

try:
    import qrcode
    from qrcode.image.svg import SvgPathImage
except ImportError:  # pragma: no cover - optional dependency fallback
    qrcode = None
    SvgPathImage = None  # type: ignore[assignment]


PRIVATE_IPV4_RANGES = (
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
)


def _is_preferred_ipv4(address: str) -> bool:
    try:
        candidate = ipaddress.ip_address(address)
    except ValueError:
        return False
    if not isinstance(candidate, ipaddress.IPv4Address):
        return False
    if candidate.is_loopback or candidate.is_link_local or candidate.is_multicast or candidate.is_unspecified:
        return False
    return any(candidate in network for network in PRIVATE_IPV4_RANGES)


def _address_rank(address: str) -> tuple[int, str]:
    try:
        candidate = ipaddress.ip_address(address)
    except ValueError:
        return (99, address)

    host_priority = 0
    if isinstance(candidate, ipaddress.IPv4Address) and int(str(candidate).rsplit(".", maxsplit=1)[-1]) == 1:
        host_priority = 1

    if candidate in PRIVATE_IPV4_RANGES[0]:
        return (0 + host_priority, address)
    if candidate in PRIVATE_IPV4_RANGES[1]:
        return (2 + host_priority, address)
    if candidate in PRIVATE_IPV4_RANGES[2]:
        return (4 + host_priority, address)
    if candidate.is_loopback or candidate.is_link_local:
        return (98, address)
    return (20, address)


def _build_qr_svg(value: str) -> str | None:
    if qrcode is None or SvgPathImage is None:
        return None

    qr = qrcode.QRCode(border=1, box_size=8)
    qr.add_data(value)
    qr.make(fit=True)
    image = qr.make_image(image_factory=SvgPathImage)
    buffer = io.BytesIO()
    image.save(buffer)
    return buffer.getvalue().decode("utf-8")


@router.get("/network-info")
def network_info(request: Request) -> dict[str, list[str] | str | None]:
    port = request.url.port or (443 if request.url.scheme == "https" else 80)
    addresses: list[str] = []
    preferred_address: str | None = None

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            candidate = sock.getsockname()[0]
            if candidate and _is_preferred_ipv4(candidate):
                preferred_address = candidate
                addresses.append(candidate)
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET):
            candidate = info[4][0]
            if candidate and _is_preferred_ipv4(candidate) and candidate not in addresses:
                addresses.append(candidate)
    except OSError:
        pass

    addresses.sort(key=_address_rank)
    if preferred_address and preferred_address in addresses and _address_rank(preferred_address)[0] <= _address_rank(addresses[0])[0]:
        addresses.remove(preferred_address)
        addresses.insert(0, preferred_address)
    urls = [f"{request.url.scheme}://{address}:{port}" for address in addresses]
    primary_url = urls[0] if urls else None
    return {
        "hostname": socket.gethostname(),
        "primary_url": primary_url,
        "qr_svg": _build_qr_svg(primary_url) if primary_url else None,
        "urls": urls,
    }


@router.get("/authorized-folders")
def authorized_folders(request: Request, response: Response) -> dict:
    if os.environ.get("SHIZHEN_REQUIRE_GATEWAY") != "1" or os.environ.get("SHIZHEN_PROXY_TOKEN"):
        raise HTTPException(status_code=404)
    uid = request.headers.get("x-trim-userid", "")
    if not (0 < len(uid) <= 10 and uid.isascii() and uid.isdigit() and uid == os.environ.get("SHIZHEN_ALLOWED_USERID")):
        raise HTTPException(status_code=403, detail="仅拾帧绑定的 NAS 账号可以查看授权目录")
    try:
        folders = readable_shared_folders(int(uid))
    except AuthorizationUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    response.headers["Cache-Control"] = "no-store"
    return {"folders": folders}


@router.post("/check-folder-permissions")
def check_folder_permissions(payload: FolderPermissionRequest, request: Request, response: Response) -> dict:
    if not get_service(request).fnos_store:
        raise HTTPException(status_code=404)
    response.headers["Cache-Control"] = "no-store"
    return check_folders(payload.source_dir, payload.archive_dir, payload.trash_dir)


@router.post("/pick-folder", response_model=FolderListing)
def pick_folder(payload: dict[str, str], request: Request) -> FolderListing:
    initial = payload.get("initial", "")
    listing = get_service(request).pick_folder(initial)
    return FolderListing(**listing)


@router.post("/debug/export-log", response_model=DebugExportResult)
def debug_export_log(payload: DebugExportRequest, request: Request) -> DebugExportResult:
    """只上传客户端今日日志到 NAS；文件写盘在 service.export_client_debug_log。"""
    rid = (request.headers.get("x-req-id") or "").strip()[:24]
    return DebugExportResult(**get_service(request).export_client_debug_log(payload, rid=rid))
