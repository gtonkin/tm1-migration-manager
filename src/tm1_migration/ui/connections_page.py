"""Connections: add, edit, clone, delete, import from TM1 Health Check or PAW Workbench, set the API key or OAuth
client secret (OS keychain), test the login and read the TM1 version. Taken from TM1 Health Check."""

from __future__ import annotations

import time
from pathlib import Path

from nicegui import ui
from pydantic import ValidationError

from ..core import config as cfgmod
from ..core import secrets
from ..core.config import KIND_LABELS, Connection
from ..core.state import get_state
from .common import describe_error, frame, pick

KEY_BADGE = {"keychain": ("{label} in keychain", "positive"), "env": ("{label} from env var", "info"),
             "missing": ("No {label}", "negative")}


@ui.page("/")
def connections_page() -> None:
    st = get_state()
    with frame("Connections"):
        ui.markdown(
            "Connections are saved in `connections.yaml` (no secrets). API keys (PA as a Service, TM1 v12) and OAuth "
            "client secrets (PA on Cloud, TM1 v11) are saved in your OS keychain under the same names as TM1 Health "
            "Check and PAW Workbench, so keys you saved there work here too. Phase 1 only reads from both databases. "
            "Pick the Source and Target here or on the Compare tab.")
        with ui.row():
            ui.button("Add connection", icon="add", on_click=lambda: edit_dialog(None))
            ui.button("Import from Health Check or PAW Workbench", icon="download",
                      on_click=lambda: import_dialog()).props("flat")
            ui.button("Reload file", icon="refresh", on_click=lambda: (st.reload_config(), cards.refresh())).props("flat")

        ui.label("Drag a card by its title bar to reorder. Cards sit two to a row, so put a Source and its usual "
                 "Target next to each other. The order is saved in connections.yaml and used in the pickers.") \
            .classes("text-sm text-gray-600")
        drag: dict[str, str | None] = {"id": None}

        @ui.refreshable
        def cards() -> None:
            if not st.config.connections:
                ui.label("No connections yet.").classes("text-gray-500")
            with ui.element("div").classes("grid grid-cols-2 gap-4 w-[74rem] max-w-full").mark("conn-grid"):
                for c in st.config.connections:
                    card(c)

        def move(conn_id: str, to_id: str) -> None:
            """Put conn_id where to_id is (the cards in between shift up one) and save."""
            ids = [c.id for c in st.config.connections]
            if conn_id == to_id or conn_id not in ids or to_id not in ids:
                return
            moved = st.config.connections.pop(ids.index(conn_id))
            st.config.connections.insert(ids.index(to_id), moved)
            st.save_config()
            cards.refresh()

        def step(conn_id: str, by: int) -> None:
            ids = [c.id for c in st.config.connections]
            i = ids.index(conn_id) + by
            if 0 <= i < len(ids):
                move(conn_id, ids[i])

        def card(c: Connection) -> None:
            src = secrets.key_source(c.id)
            text, color = KEY_BADGE[src]
            text = text.format(label=c.secret_label)
            text = text[0].upper() + text[1:]
            box = ui.card().classes("w-full").props("draggable=true").mark(f"conn-{c.id}")
            box.on("dragstart", lambda c=c: drag.update(id=c.id))
            box.on("dragend", lambda: drag.update(id=None))
            box.on("dragover.prevent", lambda: None)
            box.on("drop.prevent", lambda c=c: (move(drag["id"], c.id) if drag["id"] else None, drag.update(id=None)))
            with box:
                with ui.row().classes("items-center w-full cursor-move"):
                    ui.icon("drag_indicator").classes("text-gray-400").tooltip("Drag to reorder")
                    ui.label(c.name).classes("text-lg font-semibold")
                    if c.id == st.config.default:
                        ui.badge("default", color="primary")
                    if st.source and c.id == st.source[0]:
                        ui.badge("source", color="teal")
                    if st.target and c.id == st.target[0]:
                        ui.badge("target", color="orange")
                    if c.role != "other":
                        ui.badge(c.role, color="red" if c.role == "prod" else "grey")
                    if c.allow_deploy:
                        ui.badge("deploy allowed", color="deep-orange").tooltip(
                            "The Deploy tab may write to this connection's databases")
                    ui.space()
                    ui.badge(text, color=color)
                with ui.column().classes("gap-0 text-sm"):
                    ui.label(f"id: {c.id}")
                    ui.label(f"host: {c.pa_host}")
                    ui.label(KIND_LABELS[c.kind]).classes("font-medium")
                    if c.is_oauth:
                        ui.label(f"client id: {c.client_id}   redirect: {c.redirect_uri}").classes("break-all")
                        if c.tenant_id:
                            ui.label(f"tenant: {c.tenant_id}")
                    else:
                        ui.label(f"tenant: {c.tenant_id}   user: {c.username}")
                    ui.label(f"databases: {', '.join(c.databases) or '-'}")
                    ui.label(f"PAW base: {c.paw_base}").classes("text-gray-500 break-all")
                    ui.label(f"API root: {c.api_root}" + ("" if c.api_path else "  (detected at sign-in)")) \
                        .classes("text-gray-500 break-all")
                result = ui.label().classes("text-sm")
                with ui.row().classes("gap-1 flex-wrap"):
                    ui.button("Use as Source", on_click=lambda c=c: use(c.id, "source")).props("dense no-caps")
                    ui.button("Use as Target", on_click=lambda c=c: use(c.id, "target")).props("dense no-caps")
                    ui.button("Test login", on_click=lambda c=c, r=result: test(c, r)).props("dense no-caps outline")
                    ui.button("Set client secret" if c.is_oauth else "Set API key",
                              on_click=lambda c=c: key_dialog(c)).props("dense no-caps outline")
                with ui.row().classes("gap-1 w-full"):
                    ui.button(icon="edit", on_click=lambda c=c: edit_dialog(c)).props("dense flat").tooltip("Edit")
                    ui.button(icon="content_copy", on_click=lambda c=c: edit_dialog(c, clone=True)).props(
                        "dense flat").tooltip("Clone")
                    ui.button(icon="star", on_click=lambda c=c: make_default(c.id)).props("dense flat").tooltip(
                        "Make default")
                    ui.button(icon="delete", on_click=lambda c=c: delete(c)).props("dense flat color=negative")
                    ui.space()
                    ui.button(icon="arrow_back", on_click=lambda c=c: step(c.id, -1)).props("dense flat").tooltip(
                        "Move earlier")
                    ui.button(icon="arrow_forward", on_click=lambda c=c: step(c.id, 1)).props("dense flat").tooltip(
                        "Move later")

        async def use(conn_id: str, side: str) -> None:
            c = st.conn(conn_id)
            if side == "source":
                st.settings.source_conn, st.settings.source_db = conn_id, c.database if c else None
            else:
                st.settings.target_conn, st.settings.target_db = conn_id, c.database if c else None
            st.save_settings()
            ui.navigate.reload()

        async def test(c: Connection, label) -> None:
            label.set_text("Finish signing in in the browser window…" if c.is_oauth else "Signing in…")
            try:
                user = await st.session(c.id).login()
                who = pick(user or {}, "name", "displayName", "email", "id", default="(no user details)")
                sess = st.session(c.id)
                if sess.tokens:
                    extra = f"Token valid {int((sess.tokens.expires_at - time.time()) // 60)} min" + \
                        (", refresh token held" if sess.tokens.refresh_token else ", no refresh token")
                else:
                    extra = "Cookies: " + (", ".join(sess.cookie_names) or "none")
                try:
                    version = await st.tm1(c.id).product_version()
                    tm1 = f"TM1 {version} on database {c.database}."
                except Exception as exc:  # signed in, but the database did not answer
                    tm1 = f"Signed in, but database '{c.database}' did not answer: {describe_error(exc)}"
                label.set_text(f"OK: signed in as {who}. {extra}. {tm1}")
                label.classes(replace="text-sm text-green-700")
            except Exception as exc:
                label.set_text(describe_error(exc))
                label.classes(replace="text-sm text-red-700 whitespace-pre-wrap")

        def import_dialog() -> None:
            with ui.dialog() as dlg, ui.card().classes("w-[36rem]"):
                ui.label("Import connections from TM1 Health Check or PAW Workbench").classes("text-lg")
                ui.label("Pick the other app's connections.yaml. Connections with a new id are added; existing ids "
                         "are left alone. Keys stay in the keychain, so nothing needs re-entering.").classes(
                    "text-sm text-gray-600")
                from .. import paths
                found = [str(p) for p in paths.SIBLING_CONFIGS if p.exists()]
                f_path = ui.input("Path to connections.yaml", value=found[0] if found else "",
                                  placeholder=r"C:\Users\you\Projects\TM1 Health Check\connections.yaml").classes("w-full")
                if found:
                    with ui.row().classes("gap-1"):
                        for fp in found:
                            ui.button(Path(fp).parent.name,
                                      on_click=lambda fp=fp: f_path.set_value(fp)).props("dense flat no-caps")
                msg = ui.label().classes("text-sm")

                def go() -> None:
                    from pathlib import Path
                    p = Path((f_path.value or "").strip().strip('"'))
                    if p.is_dir():
                        p = p / "connections.yaml"
                    try:
                        other = cfgmod.load(p) if p.exists() else None
                    except Exception as exc:
                        msg.set_text(f"Could not read it: {exc}")
                        return
                    if other is None:
                        msg.set_text(f"Not found: {p}")
                        return
                    have = {c.id for c in st.config.connections}
                    added = [c for c in other.connections if c.id not in have]
                    for c in added:
                        st.config.upsert(c.model_copy(update={"read_only": True, "allow_deploy": False}))
                    st.save_config()
                    ui.notify(f"Imported {len(added)} connection(s)", type="positive")
                    dlg.close()
                    ui.navigate.reload()

                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")
                    ui.button("Import", on_click=go)
            dlg.open()

        def make_default(conn_id: str) -> None:
            st.config.default = conn_id
            st.save_config()
            cards.refresh()

        def delete(c: Connection) -> None:
            with ui.dialog() as dlg, ui.card():
                ui.label(f"Delete connection '{c.name}'? Its {c.secret_label} is removed from the keychain too.")
                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")

                    async def go():
                        await st.drop_session(c.id)
                        st.config.remove(c.id)
                        st.save_config()
                        secrets.delete_api_key(c.id)
                        if st.settings.source_conn == c.id:
                            st.settings.source_conn = None
                        if st.settings.target_conn == c.id:
                            st.settings.target_conn = None
                        st.save_settings()
                        dlg.close()
                        cards.refresh()

                    ui.button("Delete", color="negative", on_click=go)
            dlg.open()

        def key_dialog(c: Connection) -> None:
            with ui.dialog() as dlg, ui.card().classes("w-[28rem]"):
                label = c.secret_label
                ui.label(f"{label[0].upper() + label[1:]} for {c.name}").classes("text-lg")
                if c.is_oauth:
                    ui.label("Shown to the Subscription admin in PAW under Administration > Integrations when the "
                             "OAuth client is created. Stored in the OS keychain and never shown again. Saving "
                             "it and testing opens your browser to sign in.").classes("text-sm text-gray-600")
                else:
                    ui.label("Generate it in PAW: your name (top right) > Manage API key. It is stored in the OS "
                             "keychain and is never shown again.").classes("text-sm text-gray-600")
                key = ui.input(label[0].upper() + label[1:], password=True,
                               password_toggle_button=False).classes("w-full")
                test_after = ui.checkbox("Test login after saving", value=True)
                msg = ui.label().classes("text-sm")
                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")
                    ui.button(f"Remove {label}", on_click=lambda: (secrets.delete_api_key(c.id), dlg.close(),
                                                              cards.refresh())).props("flat color=negative")

                    async def save():
                        try:
                            secrets.set_api_key(c.id, key.value or "")
                        except Exception as exc:
                            msg.set_text(f"Could not save: {exc}")
                            return
                        key.value = ""
                        await st.drop_session(c.id)
                        if test_after.value:
                            try:
                                await st.session(c.id).login()
                                ui.notify(f"{label} saved and login works", type="positive")
                            except Exception as exc:
                                ui.notify(f"{label} saved, but login failed: {describe_error(exc)}", type="warning",
                                          multi_line=True)
                        dlg.close()
                        cards.refresh()

                    ui.button("Save", on_click=save)
            dlg.open()

        def edit_dialog(c: Connection | None, clone: bool = False) -> None:
            base = c.model_dump() if c else {
                "id": "", "name": "", "pa_host": "https://eu-central-1.planninganalytics.saas.ibm.com",
                "tenant_id": "", "username": "apikey", "databases": [], "verify_tls": True, "timeout_s": 30,
                "read_only": True, "allow_deploy": False, "role": "other", "kind": "paaas", "client_id": "", "redirect_uri": "http://localhost:8799/callback"}
            if clone:
                base["id"] = f"{base['id']}-copy"
                base["name"] = f"{base['name']} (copy)"
            old_id = c.id if c and not clone else None
            with ui.dialog() as dlg, ui.card().classes("w-[34rem]"):
                ui.label("Edit connection" if old_id else "New connection").classes("text-lg")
                f_name = ui.input("Name", value=base["name"]).classes("w-full")
                f_id = ui.input("Id (lower case, used for the keychain entry)", value=base["id"]).classes("w-full")
                f_kind = ui.select(KIND_LABELS, value=base["kind"], label="Version / sign-in").classes("w-full")
                f_host = ui.input("PA host", value=base["pa_host"]).classes("w-full")
                f_tenant = ui.input("Tenant id", value=base["tenant_id"]).classes("w-full")
                f_user = ui.input("Username", value=base["username"]).classes("w-full")
                f_client = ui.input("OAuth client id", value=base["client_id"]).classes("w-full")
                f_redirect = ui.input("Redirect URI (must be registered on the OAuth client)",
                                      value=base["redirect_uri"]).classes("w-full")
                oauth_note = ui.label(
                    "A Subscription admin creates the OAuth client in PAW under Administration > Integrations and "
                    "adds this redirect URI to its list. Tenant id is optional here.").classes(
                    "text-xs text-gray-600")

                def show_kind() -> None:
                    o = f_kind.value == "paoc"
                    f_user.set_visibility(not o)
                    f_client.set_visibility(o)
                    f_redirect.set_visibility(o)
                    oauth_note.set_visibility(o)
                    f_tenant.props(f'label="{"Tenant id (optional)" if o else "Tenant id"}"')

                f_kind.on_value_change(lambda _: show_kind())
                show_kind()
                f_dbs = ui.input("Databases (comma separated; the first is the default)", value=", ".join(base["databases"])).classes("w-full")
                f_api = ui.input("API path (leave empty to detect at sign-in)", value=base.get("api_path") or "",
                                 placeholder="/api/{tenant}/v1").classes("w-full")
                with ui.row():
                    f_tls = ui.checkbox("Verify TLS", value=base["verify_tls"])
                    f_timeout = ui.number("Timeout (s)", value=base["timeout_s"], min=1, max=600).classes("w-28")
                f_role = ui.select({"dev": "Development", "test": "Test", "prod": "Production", "other": "Other"},
                                   value=base.get("role", "other"), label="Role").classes("w-48")
                f_deploy = ui.checkbox("Allow deploy: lets the Deploy tab write to this connection's databases "
                                       "(test or scratch databases; a prod Target also asks you to type the "
                                       "package name).", value=base.get("allow_deploy", False))
                err = ui.label().classes("text-sm text-red-700 whitespace-pre-wrap")
                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")

                    async def save():
                        try:
                            new = Connection(
                                id=(f_id.value or "").strip(), name=f_name.value or "", pa_host=f_host.value or "",
                                kind=f_kind.value, client_id=f_client.value or "",
                                redirect_uri=f_redirect.value or "http://localhost:8799/callback",
                                tenant_id=f_tenant.value or "", username=f_user.value or "apikey",
                                databases=[d.strip() for d in (f_dbs.value or "").split(",") if d.strip()],
                                verify_tls=f_tls.value, read_only=True, timeout_s=float(f_timeout.value or 30),
                                allow_model_changes=bool(base.get("allow_model_changes", False)),
                                role=f_role.value or "other", allow_deploy=bool(f_deploy.value),
                                api_path=f_api.value or None)
                            st.config.upsert(new, replace_id=old_id)
                        except (ValidationError, ValueError) as exc:
                            err.set_text(_errors(exc))
                            return
                        if old_id and old_id != new.id:
                            secrets.rename_key(old_id, new.id)
                            await st.drop_session(old_id)
                            for side in ("source_conn", "target_conn"):
                                if getattr(st.settings, side) == old_id:
                                    setattr(st.settings, side, new.id)
                        if st.settings.source_conn is None:
                            st.settings.source_conn = new.id
                        st.save_settings()
                        st.save_config()
                        dlg.close()
                        ui.navigate.reload()

                    ui.button("Save", on_click=save)
            dlg.open()

        cards()


def _errors(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "\n".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
    return str(exc)
