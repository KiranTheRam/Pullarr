from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from .. import kavita, notifications, settings_service
from ..db import get_session
from ..download.qbittorrent import QbtError, category_path, import_path_warning, test_connection
from ..download.torrent import TorrentClientError
from ..download.transmission import TransmissionClient
from ..metadata.comicvine import ComicVineError, provider as comicvine
from ..metadata.metron import MetronError, provider as metron
from ..schemas import (
    ComicVineTestIn,
    KavitaLibraryOut,
    KavitaTestIn,
    KavitaTestOut,
    MetronTestIn,
    ProwlarrImportIn,
    ProwlarrIndexerOut,
    SuwayomiSourceOut,
    SuwayomiTestIn,
    SuwayomiTestOut,
    TorrentClientTestIn,
    WebhookTestIn,
)

router = APIRouter(prefix="/settings", tags=["settings"])

MASK = "••••••••"

# Exact matching includes scheme, port and base path: a reverse proxy can
# route two paths on one host to entirely different services.
SECRET_DESTINATIONS = {
    "metron_password": ("metron_username",),
    "webhook_secret": ("webhook_url",),
    "kavita_api_key": ("kavita_url",),
    "qbittorrent_password": ("qbittorrent_url", "qbittorrent_username"),
    "transmission_password": ("transmission_url", "transmission_username"),
    "suwayomi_password": ("suwayomi_url", "suwayomi_username"),
}


def retained_secret(current: dict[str, str], key: str, destination: dict[str, str]) -> str:
    """A saved secret, only if it is going back where it was entered for."""
    if any(destination[k] != current.get(k, "") for k in SECRET_DESTINATIONS[key]):
        raise HTTPException(422, f"Destination changed: re-enter {key} before testing or saving")
    return current.get(key, "")


@router.get("")
async def get_settings(session: AsyncSession = Depends(get_session)) -> dict[str, str]:
    values = await settings_service.get_all(session)
    from ..sources.torznab import mask_indexers
    values["torznab_indexers"] = mask_indexers(values["torznab_indexers"])
    for key in settings_service.SECRET_KEYS:
        if values.get(key):
            values[key] = MASK
    return values


@router.put("")
async def update_settings(
    body: dict[str, str], session: AsyncSession = Depends(get_session)
) -> dict[str, str]:
    # ignore masked secrets that the user did not change
    to_save = {k: v for k, v in body.items() if v != MASK}
    current = await settings_service.get_all(session)
    merged = {**current, **to_save}
    for key, fields in SECRET_DESTINATIONS.items():
        if current.get(key) and key not in to_save:
            retained_secret(current, key, {k: merged[k] for k in fields})
    try:
        if "torznab_indexers" in to_save:
            from ..sources.torznab import restore_keys
            to_save["torznab_indexers"] = restore_keys(
                to_save["torznab_indexers"], await settings_service.get(session, "torznab_indexers")
            )
        await settings_service.set_many(session, to_save)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    from ..jobs.scheduler import apply_schedule
    saved = await get_settings(session)
    apply_schedule(saved)
    return saved


@router.post("/webhook/test")
async def webhook_test(body: WebhookTestIn, session: AsyncSession = Depends(get_session)):
    secret = body.secret
    if secret == MASK:
        secret = retained_secret(
            await settings_service.get_all(session), "webhook_secret", {"webhook_url": body.url},
        )
    ok = await notifications.send_webhook(
        body.url, secret, {"app": notifications.APP_NAME, "event": "test", "series_id": 0}
    )
    if not ok:
        raise HTTPException(400, "Webhook endpoint rejected the test event or is unreachable")
    return {"ok": True}


@router.post("/suwayomi/test", response_model=SuwayomiTestOut)
async def suwayomi_test(body: SuwayomiTestIn, session: AsyncSession = Depends(get_session)):
    """Verify the connection and return the sources installed in Suwayomi, so
    the settings page can offer them as Pullarr sources."""
    from ..sources import suwayomi

    password = body.password
    if password == MASK:
        password = retained_secret(await settings_service.get_all(session), "suwayomi_password", {
            "suwayomi_url": body.url, "suwayomi_username": body.username,
        })
    try:
        suwayomi.validate_url(body.url)
        if body.auth not in suwayomi.AUTH_MODES:
            raise ValueError("Unknown Suwayomi login type")
        client = suwayomi.SuwayomiClient(
            suwayomi.Connection(body.url, body.auth, body.username, password))
        version = await client.server_version()
        found = await client.list_sources()
    except (suwayomi.SuwayomiError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return SuwayomiTestOut(
        ok=True, version=version, warning=suwayomi.version_warning(version),
        sources=[
            SuwayomiSourceOut(
                id=str(s["id"]), name=str(s.get("displayName") or s.get("name") or s["id"]),
                lang=str(s.get("lang") or ""), nsfw=s.get("contentWarning") == "NSFW",
            )
            for s in found
        ],
    )


@router.post("/prowlarr/indexers", response_model=list[ProwlarrIndexerOut])
async def prowlarr_indexers(body: ProwlarrImportIn):
    """List Prowlarr's torrent indexers for the settings page to add. The
    connection itself is not saved."""
    from ..sources.prowlarr import ProwlarrError, list_indexers

    try:
        return await list_indexers(body.url, body.api_key)
    except ProwlarrError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/qbittorrent/test")
async def qbt_test(body: TorrentClientTestIn, session: AsyncSession = Depends(get_session)):
    current = await settings_service.get_all(session)
    category = current["qbittorrent_category"] if body.category is None else body.category
    if not category.strip():
        raise HTTPException(422, "qBittorrent category cannot be empty")
    password = body.password
    if password == MASK:
        password = retained_secret(
            current, "qbittorrent_password",
            {"qbittorrent_url": body.url, "qbittorrent_username": body.username},
        )
    try:
        version, base = await test_connection(body.url, body.username, password)
    except QbtError as exc:
        raise HTTPException(400, str(exc)) from exc
    path = category_path(base, category)
    warning = await run_in_threadpool(import_path_warning, path)
    return {"ok": True, "version": version, "import_path": path, "warning": warning}


@router.post("/transmission/test")
async def transmission_test(body: TorrentClientTestIn, session: AsyncSession = Depends(get_session)):
    password = body.password
    if password == MASK:
        password = retained_secret(
            await settings_service.get_all(session), "transmission_password",
            {"transmission_url": body.url, "transmission_username": body.username},
        )
    try:
        client = TransmissionClient(body.url, body.username, password)
        try:
            version = await client.version()
        finally:
            await client.close()
    except TorrentClientError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "version": version}


@router.post("/kavita/test", response_model=KavitaTestOut)
async def kavita_test(body: KavitaTestIn, session: AsyncSession = Depends(get_session)):
    """Verify the connection and return the libraries, so the settings page can
    offer real libraries to map root folders onto."""
    api_key = body.api_key
    if api_key == MASK or not api_key:
        api_key = retained_secret(
            await settings_service.get_all(session), "kavita_api_key", {"kavita_url": body.url},
        )
    try:
        version, libraries = await kavita.test_connection(body.url, api_key)
    except kavita.KavitaError as exc:
        raise HTTPException(400, str(exc)) from exc
    return KavitaTestOut(
        ok=True, version=version,
        libraries=[
            KavitaLibraryOut(id=lib.id, name=lib.name, folders=lib.folders)
            for lib in libraries
        ],
    )


@router.post("/comicvine/test")
async def comicvine_test(body: ComicVineTestIn, session: AsyncSession = Depends(get_session)):
    api_key = body.api_key
    if api_key == MASK:
        api_key = await settings_service.get(session, "comicvine_api_key")
    comicvine.configure(api_key)
    try:
        results = await comicvine.search("Batman", limit=1)
    except ComicVineError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(400, f"ComicVine request failed: {exc}") from exc
    if not results:
        raise HTTPException(400, "ComicVine responded but returned no results")
    return {"ok": True}


@router.post("/metron/test")
async def metron_test(body: MetronTestIn, session: AsyncSession = Depends(get_session)):
    username = body.username
    password = body.password
    if password == MASK:
        password = retained_secret(
            await settings_service.get_all(session), "metron_password", {"metron_username": username},
        )
    metron.configure(username, password)
    try:
        result = await metron.test()
    except MetronError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(400, f"Metron request failed: {exc}") from exc
    return result
