from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from html import escape
from datetime import datetime
from zoneinfo import ZoneInfo
import json

from app.new_ui import (
    SchoolPermissionRoute, _db, _school_page, _require_permission,
    _ensure_user_permissions_table, _audit
)

router = APIRouter(route_class=SchoolPermissionRoute)
_SCHEMA_READY = False

WORKSPACES = {
    "facilities": {
        "title": "Facilities & Assets",
        "view": "support_staff.facilities.view",
        "edit": "support_staff.facilities.edit",
        "sections": {
            "register": "Facilities Register",
            "rooms": "Classrooms & Room Allocation",
            "assets": "Furniture & Equipment Register",
            "maintenance": "Maintenance Requests & Work Orders",
            "history": "Repairs & Maintenance History",
            "reports": "Facilities & Assets Reports",
        },
    },
    "inventory": {
        "title": "Inventory & Stores",
        "view": "support_staff.inventory.view",
        "edit": "support_staff.inventory.edit",
        "sections": {
            "items": "Inventory Register",
            "transactions": "Stock Receipts & Issues",
            "requisitions": "Stock Requisitions & Approvals",
            "reports": "Stock Reports",
        },
    },
    "transport": {
        "title": "Transport Management",
        "view": "support_staff.transport.view",
        "edit": "support_staff.transport.edit",
        "sections": {
            "vehicles": "Vehicle Register",
            "routes": "Routes & Stops",
            "allocations": "Student Transport Allocation",
            "trip-logs": "Transport Attendance & Trip Logs",
            "reports": "Transport Reports",
        },
    },
    "health": {
        "title": "Health & Welfare",
        "view": "support_staff.health_welfare.view",
        "edit": "support_staff.health_welfare.edit",
        "sections": {
            "profiles": "Student Health Profiles",
            "visits": "Clinic Visits",
            "reports": "Health & Welfare Reports",
        },
    },
    "welfare": {
        "title": "Health & Welfare",
        "view": "support_staff.health_welfare.view",
        "edit": "support_staff.health_welfare.edit",
        "sections": {"cases": "Student Welfare Cases"},
    },
}

def _prepare(cur):
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    cur.execute("""CREATE TABLE IF NOT EXISTS ds_support_workspace_records (
        id BIGSERIAL PRIMARY KEY, school_id BIGINT NOT NULL,
        workspace VARCHAR(40) NOT NULL, record_type VARCHAR(60) NOT NULL,
        title TEXT NOT NULL, reference TEXT, status VARCHAR(40) NOT NULL DEFAULT 'Open',
        location TEXT, assigned_to TEXT, quantity NUMERIC, unit TEXT, details TEXT,
        created_by BIGINT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    cur.execute("CREATE INDEX IF NOT EXISTS ds_support_workspace_idx ON ds_support_workspace_records (school_id, workspace, record_type)")
    _SCHEMA_READY = True

def _allowed(request, sid, permission):
    role = str(request.session.get("role") or "").lower()
    if role in ("school_admin", "registrar"):
        return True
    if role != "support_staff":
        return False
    if not _require_permission(request, sid, "support_staff_portal.view"):
        return False
    con = _db()
    try:
        cur = con.cursor()
        _ensure_user_permissions_table(cur, con)
        uid = int(request.session.get("user_id") or 0)
        row = cur.execute(
            "SELECT enabled FROM user_permissions WHERE school_id=? AND user_id=? AND permission=? LIMIT 1",
            (sid, uid, permission),
        ).fetchone()
        if row is not None:
            return bool(row["enabled"])
        row = cur.execute(
            "SELECT enabled FROM roles_permissions WHERE school_id=? AND role='support_staff' AND permission=? ORDER BY id DESC LIMIT 1",
            (sid, permission),
        ).fetchone()
        return bool(row["enabled"]) if row is not None else False
    finally:
        con.close()

def _path(prefix, section):
    return "/app/%s/%s" % (prefix, section)

def _render(request, prefix, section):
    role = str(request.session.get("role") or "").lower()
    if "email" not in request.session or role not in ("school_admin", "registrar", "support_staff"):
        return RedirectResponse("/login", 303)
    cfg = WORKSPACES[prefix]
    sid = int(request.session.get("school_id") or 0)
    if not sid or section not in cfg["sections"]:
        return HTMLResponse("Workspace page not found.", 404)
    if role == "support_staff" and not _allowed(request, sid, cfg["view"]):
        return HTMLResponse("This workspace has not been enabled for your Support Staff account. Contact the school administrator.", 403)
    con = _db()
    try:
        cur = con.cursor()
        _prepare(cur)
        if section == "reports":
            if prefix == "health":
                records = cur.execute(
                    "SELECT record_type,status,COUNT(*) AS total FROM ds_support_workspace_records WHERE school_id=? AND workspace IN ('health','welfare') GROUP BY record_type,status ORDER BY record_type,status",
                    (sid,),
                ).fetchall()
            else:
                records = cur.execute(
                    "SELECT record_type,status,COUNT(*) AS total FROM ds_support_workspace_records WHERE school_id=? AND workspace=? GROUP BY record_type,status ORDER BY record_type,status",
                    (sid, prefix),
                ).fetchall()
            entries = []
        else:
            entries = cur.execute(
                "SELECT * FROM ds_support_workspace_records WHERE school_id=? AND workspace=? AND record_type=? ORDER BY id DESC LIMIT 150",
                (sid, prefix, section),
            ).fetchall()
            records = []
        if prefix == "health":
            total = cur.execute("SELECT COUNT(*) AS n FROM ds_support_workspace_records WHERE school_id=? AND workspace IN ('health','welfare')", (sid,)).fetchone()["n"]
        else:
            total = cur.execute(
                "SELECT COUNT(*) AS n FROM ds_support_workspace_records WHERE school_id=? AND workspace=?",
                (sid, prefix),
            ).fetchone()["n"]
    finally:
        con.close()
    can_edit = role in ("school_admin", "registrar") or _allowed(request, sid, cfg["edit"])
    page_title = cfg["sections"][section]
    tabs = "".join(
        "<a class='%s' href='%s'>%s</a>" % (
            "active" if key == section else "",
            _path(prefix, key), escape(label)
        ) for key, label in cfg["sections"].items()
    )
    if prefix == "health":
        tabs += "<a href='/app/welfare/cases'>Student Welfare Cases</a>"
    elif prefix == "welfare":
        tabs = "<a href='/app/health/profiles'>Student Health Profiles</a><a href='/app/health/visits'>Clinic Visits</a>" + tabs

    privacy = "<p class='ws-privacy'>Health and welfare records are confidential. Access and changes are recorded. Only enter information needed for an assigned school duty.</p>" if prefix in ("health", "welfare") else ""
    form_html = ""
    if section != "reports" and can_edit:
        form_html = """<section class='ws-panel'><h2>Add / Update Record</h2>
<form method='post' action='%s/save' class='ws-form'>
<input type='hidden' name='record_id' id='ws-id'>
<label>Record name<input name='title' id='ws-title' required maxlength='180'></label>
<label>Reference / Code<input name='reference' id='ws-reference' maxlength='100'></label>
<div class='ws-row'><label>Status<select name='status' id='ws-status'><option>Open</option><option>In Progress</option><option>Pending</option><option>Approved</option><option>Completed</option><option>Rejected</option><option>Closed</option></select></label>
<label>Location / Route<input name='location' id='ws-location' maxlength='180'></label>
<label>Assigned To<input name='assigned_to' id='ws-assigned' maxlength='160'></label></div>
<div class='ws-row'><label>Quantity<input name='quantity' id='ws-quantity' type='number' min='0' step='0.01'></label>
<label>Unit<input name='unit' id='ws-unit' maxlength='40'></label></div>
<label>Notes / Details<textarea name='details' id='ws-details' rows='3' maxlength='4000'></textarea></label>
<div class='ws-actions'><button class='ws-primary'>Save Record</button><button type='button' class='ws-secondary' onclick='wsClear()'>Clear</button></div></form></section>""" % _path(prefix, section)
    elif section != "reports":
        form_html = "<p class='ws-readonly'>You have view-only access to this workspace.</p>"
    if section == "reports":
        rows = "".join("<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (escape(str(x["record_type"])), escape(str(x["status"])), int(x["total"])) for x in records)
        table = "<section class='ws-panel'><h2>Workspace Summary</h2><table><thead><tr><th>Record Type</th><th>Status</th><th>Total</th></tr></thead><tbody>%s</tbody></table></section>" % (rows or "<tr><td colspan='3'>No records yet.</td></tr>")
    else:
        rows = []
        for x in entries:
            rid = int(x["id"])
            actions = ""
            if can_edit:
                data = json.dumps({"id": rid, **{k: str(x[k] or "") for k in ("title","reference","status","location","assigned_to","quantity","unit","details")}})
                data = data.replace("</", "<\\/")
                actions = "<button type='button' class='ws-small' onclick='wsEdit(%s)'>Edit</button><form class='ws-delete' method='post' action='%s/delete/%s' onsubmit='return confirm(\"Delete this record?\")'><button class='ws-small danger'>Delete</button></form>" % (escape(data), _path(prefix, section), rid)
            rows.append("<tr><td><b>%s</b><small>%s</small></td><td>%s</td><td>%s</td><td>%s</td><td>%s %s</td><td>%s</td></tr>" % (
                escape(str(x["title"] or "")), escape(str(x["reference"] or "")),
                escape(str(x["status"] or "")), escape(str(x["location"] or "")),
                escape(str(x["assigned_to"] or "")), escape(str(x["quantity"] or "")),
                escape(str(x["unit"] or "")), actions
            ))
        table = "<section class='ws-panel'><h2>Records · %s</h2><div class='ws-scroll'><table><thead><tr><th>Record</th><th>Status</th><th>Location</th><th>Assigned To</th><th>Quantity</th><th>Actions</th></tr></thead><tbody>%s</tbody></table></div></section>" % (len(entries), "".join(rows) or "<tr><td colspan='6'>No records have been added yet.</td></tr>")
    body = """<div class='page ws-page'><header class='ws-hero'><div><small>MABALE_ICT · SUPPORT OPERATIONS</small><h1>%s</h1><p>%s · %s workspace record(s)</p></div><a href='/app/staff-portal'>Back to Staff Portal</a></header><nav class='ws-tabs'>%s</nav>%s%s%s</div>
<style>
.ws-page{max-width:1180px;margin:auto}.ws-hero{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:20px;background:linear-gradient(120deg,#e7f1e7,#f8fbf7);border:1px solid #d5e4d5;border-radius:15px}.ws-hero small{font-size:9px;font-weight:900;letter-spacing:1px;color:#568061}.ws-hero h1{font-size:23px;color:#214a30;margin:6px 0}.ws-hero p{font-size:11px;color:#687a6c;margin:0}.ws-hero>a{font-size:11px;color:#28623d;font-weight:800;text-decoration:none}.ws-tabs{display:flex;flex-wrap:wrap;gap:7px;margin:13px 0}.ws-tabs a{padding:8px 11px;border:1px solid #dce7dc;border-radius:9px;background:#fff;color:#48604d;text-decoration:none;font-size:10px;font-weight:700}.ws-tabs a.active{background:#28543a;color:#fff}.ws-panel{margin:12px 0;padding:16px;background:#fff;border:1px solid #e0e9df;border-radius:13px}.ws-panel h2{font-size:15px;color:#28543a;margin:0 0 12px}.ws-form{display:grid;gap:10px}.ws-form label{display:grid;gap:5px;font-size:10px;font-weight:800;color:#526656}.ws-form input,.ws-form select,.ws-form textarea{box-sizing:border-box;width:100%;padding:10px;border:1px solid #dbe5dc;border-radius:8px;font:12px Arial}.ws-row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}.ws-actions{display:flex;gap:8px}.ws-primary,.ws-secondary,.ws-small{border:0;border-radius:8px;padding:9px 12px;font-size:10px;font-weight:800;cursor:pointer}.ws-primary{background:#28543a;color:white}.ws-secondary,.ws-small{background:#edf4ed;color:#31583a}.ws-small.danger{background:#fff0ee;color:#a33b30}.ws-delete{display:inline-block;margin-left:4px}.ws-scroll{overflow:auto}.ws-panel table{width:100%;border-collapse:collapse;font-size:10px}.ws-panel th,.ws-panel td{text-align:left;padding:9px;border-bottom:1px solid #edf1ec;vertical-align:top}.ws-panel th{background:#f7faf7;color:#637568;font-size:9px;text-transform:uppercase}.ws-panel td b,.ws-panel td small{display:block}.ws-panel td small{margin-top:3px;color:#8a968c}.ws-privacy,.ws-readonly{padding:11px 13px;border-radius:9px;background:#f4f8f3;color:#607360;font-size:10px;line-height:1.5}.ws-privacy{border-left:3px solid #719775}@media(max-width:700px){.ws-hero{align-items:flex-start;flex-direction:column}.ws-row{grid-template-columns:1fr}.ws-panel table{min-width:650px}}
</style>
<script>
function wsEdit(d){document.getElementById('ws-id').value=d.id||'';['title','reference','status','location','assigned_to','quantity','unit','details'].forEach(function(k){var e=document.getElementById('ws-'+(k==='assigned_to'?'assigned':k));if(e)e.value=d[k]||'';});window.scrollTo({top:0,behavior:'smooth'});}
function wsClear(){var f=document.querySelector('.ws-form');if(f)f.reset();document.getElementById('ws-id').value='';}
</script>""" % (escape(cfg["title"]), escape(page_title), int(total), tabs, privacy, form_html, table)
    return _school_page(request, page_title, body)

async def _save(request, prefix, section):
    role = str(request.session.get("role") or "").lower()
    if "email" not in request.session or role not in ("school_admin", "registrar", "support_staff"):
        return RedirectResponse("/login", 303)
    cfg = WORKSPACES[prefix]
    sid = int(request.session.get("school_id") or 0)
    if not sid or section not in cfg["sections"]:
        return HTMLResponse("Workspace page not found.", 404)
    if role == "support_staff" and not _allowed(request, sid, cfg["edit"]):
        return HTMLResponse("You have view-only access to this workspace.", 403)
    form = await request.form()
    title = str(form.get("title") or "").strip()[:180]
    if not title:
        return HTMLResponse("A record name is required.", 400)
    try:
        raw = str(form.get("quantity") or "").strip()
        quantity = float(raw) if raw else None
        if quantity is not None and quantity < 0:
            raise ValueError()
    except ValueError:
        return HTMLResponse("Quantity must be a non-negative number.", 400)
    vals = [title, str(form.get("reference") or "").strip()[:100], str(form.get("status") or "Open")[:40],
            str(form.get("location") or "").strip()[:180], str(form.get("assigned_to") or "").strip()[:160],
            quantity, str(form.get("unit") or "").strip()[:40], str(form.get("details") or "").strip()[:4000]]
    now = datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%Y-%m-%d %H:%M:%S")
    raw_id = str(form.get("record_id") or "")
    rid = int(raw_id) if raw_id.isdigit() else 0
    con = _db()
    try:
        cur = con.cursor()
        _prepare(cur)
        if rid:
            cur.execute("UPDATE ds_support_workspace_records SET title=?,reference=?,status=?,location=?,assigned_to=?,quantity=?,unit=?,details=?,updated_at=? WHERE id=? AND school_id=? AND workspace=? AND record_type=?",
                        tuple(vals + [now, rid, sid, prefix, section]))
            action = "SUPPORT_WORKSPACE_UPDATE"
        else:
            cur.execute("INSERT INTO ds_support_workspace_records (school_id,workspace,record_type,title,reference,status,location,assigned_to,quantity,unit,details,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        tuple([sid, prefix, section] + vals + [int(request.session.get("user_id") or 0), now, now]))
            action = "SUPPORT_WORKSPACE_CREATE"
        _audit(cur, sid, request, action, cfg["title"] + ": " + title)
        con.commit()
    finally:
        con.close()
    return RedirectResponse(_path(prefix, section), 303)

def _delete(request, prefix, section, record_id):
    role = str(request.session.get("role") or "").lower()
    if "email" not in request.session or role not in ("school_admin", "registrar", "support_staff"):
        return RedirectResponse("/login", 303)
    cfg = WORKSPACES[prefix]
    sid = int(request.session.get("school_id") or 0)
    if not sid or section not in cfg["sections"]:
        return HTMLResponse("Workspace page not found.", 404)
    if role == "support_staff" and not _allowed(request, sid, cfg["edit"]):
        return HTMLResponse("You do not have permission to delete records in this workspace.", 403)
    con = _db()
    try:
        cur = con.cursor()
        _prepare(cur)
        cur.execute("DELETE FROM ds_support_workspace_records WHERE id=? AND school_id=? AND workspace=? AND record_type=?",
                    (record_id, sid, prefix, section))
        _audit(cur, sid, request, "SUPPORT_WORKSPACE_DELETE", cfg["title"] + " record #" + str(record_id))
        con.commit()
    finally:
        con.close()
    return RedirectResponse(_path(prefix, section), 303)

def _register():
    for prefix, cfg in WORKSPACES.items():
        for section in cfg["sections"]:
            def page(request: Request, _p=prefix, _s=section):
                return _render(request, _p, _s)
            async def save(request: Request, _p=prefix, _s=section):
                return await _save(request, _p, _s)
            def delete(request: Request, record_id: int, _p=prefix, _s=section):
                return _delete(request, _p, _s, record_id)
            router.add_api_route(_path(prefix, section), page, methods=["GET"], response_class=HTMLResponse)
            if section != "reports":
                router.add_api_route(_path(prefix, section) + "/save", save, methods=["POST"])
                router.add_api_route(_path(prefix, section) + "/delete/{record_id}", delete, methods=["POST"])

_register()
