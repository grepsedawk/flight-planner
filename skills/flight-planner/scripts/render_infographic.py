from __future__ import annotations

import argparse
import calendar
import html
import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


def find_chrome(explicit: str | None = None) -> str:
    """Locate a Google Chrome / Chromium binary for headless screenshot rendering."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_bin = os.environ.get("CHROME_BIN")
    if env_bin:
        candidates.append(env_bin)
    candidates.extend([
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    ])
    for cmd in ("google-chrome", "chromium", "chromium-browser"):
        resolved = shutil.which(cmd)
        if resolved:
            candidates.append(resolved)
    for c in candidates:
        if c and Path(c).is_file():
            return c
    raise RuntimeError(
        "Chrome/Chromium binary not found; pass --chrome or set CHROME_BIN"
    )


def _merc_y(lat: float) -> float:
    lat_c = max(-80.0, min(80.0, lat))
    return math.log(math.tan(math.pi / 4.0 + math.radians(lat_c) / 2.0))


def make_projector(
    lon_min: float,
    lon_max: float,
    lat_min: float,
    lat_max: float,
    width: float,
    height: float,
):
    """Return a Web-Mercator (lon, lat) -> (x, y) projector function."""
    ym0 = _merc_y(lat_min)
    ym1 = _merc_y(lat_max)
    lon_span = lon_max - lon_min or 1.0
    ym_span = ym1 - ym0 or 1.0

    def proj(lon: float, lat: float) -> tuple[float, float]:
        x = (lon - lon_min) / lon_span * width
        y = (ym1 - _merc_y(lat)) / ym_span * height
        return x, y

    return proj


def slerp_arc(
    lon1: float, lat1: float, lon2: float, lat2: float, n: int = 48
) -> list[tuple[float, float]]:
    """Compute spherical great-circle intermediate points between two coordinates."""
    p1 = (math.radians(lat1), math.radians(lon1))
    p2 = (math.radians(lat2), math.radians(lon2))

    def to_xyz(lat_r: float, lon_r: float) -> tuple[float, float, float]:
        return (
            math.cos(lat_r) * math.cos(lon_r),
            math.cos(lat_r) * math.sin(lon_r),
            math.sin(lat_r),
        )

    v1 = to_xyz(*p1)
    v2 = to_xyz(*p2)
    dot = max(-1.0, min(1.0, sum(a * b for a, b in zip(v1, v2))))
    omega = math.acos(dot)
    if omega < 1e-6:
        return [(lon1, lat1), (lon2, lat2)]
    pts: list[tuple[float, float]] = []
    sin_o = math.sin(omega)
    for i in range(n + 1):
        t = i / n
        w1 = math.sin((1.0 - t) * omega) / sin_o
        w2 = math.sin(t * omega) / sin_o
        x = w1 * v1[0] + w2 * v2[0]
        y = w1 * v1[1] + w2 * v2[1]
        z = w1 * v1[2] + w2 * v2[2]
        lat = math.degrees(math.atan2(z, math.hypot(x, y)))
        lon = math.degrees(math.atan2(y, x))
        pts.append((lon, lat))
    return pts


def _ring_to_path(ring: list[list[float]], proj) -> str:
    for i in range(len(ring) - 1):
        if abs(ring[i + 1][0] - ring[i][0]) > 180:
            return ""
    coords = [proj(pt[0], pt[1]) for pt in ring]
    if len(coords) < 3:
        return ""
    parts = [f"M{coords[0][0]:.1f},{coords[0][1]:.1f}"]
    parts.extend(f"L{x:.1f},{y:.1f}" for x, y in coords[1:])
    parts.append("Z")
    return "".join(parts)


def geojson_paths(
    geojson_path: Path,
    proj,
    exclude_names: set[str] | None = None,
    highlight_fills: dict[str, str] | None = None,
    default_fill: str = "#EBF1F6",
) -> list[tuple[str, str]]:
    """Convert GeoJSON FeatureCollection polygons into SVG path strings."""
    data = json.loads(geojson_path.read_text())
    out: list[tuple[str, str]] = []
    for feat in data.get("features", []):
        props = feat.get("properties") or {}
        name = props.get("name") or props.get("NAME") or props.get("ADMIN") or ""
        if exclude_names and name in exclude_names:
            continue
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        d_parts: list[str] = []
        if gtype == "Polygon":
            for ring in coords:
                p = _ring_to_path(ring, proj)
                if p:
                    d_parts.append(p)
        elif gtype == "MultiPolygon":
            for poly in coords:
                for ring in poly:
                    p = _ring_to_path(ring, proj)
                    if p:
                        d_parts.append(p)
        if d_parts:
            fill = (highlight_fills or {}).get(name, default_fill)
            out.append((" ".join(d_parts), fill))
    return out


def arc_svg_path(
    pts: list[tuple[float, float]], proj, dy_curve: float = 0.0
) -> tuple[str, tuple[float, float]]:
    """Project polyline coordinates to an SVG path and midpoint."""
    xy = [proj(lo, la) for lo, la in pts]
    if dy_curve != 0.0 and len(xy) > 1:
        n = len(xy) - 1
        xy = [
            (x, y + dy_curve * math.sin(math.pi * (i / n)))
            for i, (x, y) in enumerate(xy)
        ]
    d = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in xy)
    mid = xy[len(xy) // 2]
    return d, mid


def _pill_svg(
    x: float,
    y: float,
    text: str,
    sub: str,
    bg: str,
    border: str,
    w: int,
    h: int,
    filter_id: str,
    align: str = "middle",
) -> str:
    pad = 8
    w_box = max(len(text) * 7.1, len(sub) * 5.9) + pad * 2
    box_h = 31 if sub else 22
    if align == "start":
        rx = x
    elif align == "end":
        rx = x - w_box
    else:
        rx = x - w_box / 2
    rx = max(6.0, min(w - w_box - 6.0, rx))
    ry = max(6.0, min(h - box_h - 6.0, y))
    tx = rx + w_box / 2
    sub_svg = (
        f'<text x="{tx:.1f}" y="{ry + 24.5:.1f}" text-anchor="middle" font-size="9.5" font-weight="600" fill="#475569">{html.escape(sub)}</text>'
        if sub
        else ""
    )
    ty1 = ry + (13.0 if sub else 14.5)
    return (
        f'<rect x="{rx:.1f}" y="{ry:.1f}" width="{w_box:.1f}" height="{box_h}" rx="6" '
        f'fill="{html.escape(bg)}" stroke="{html.escape(border)}" stroke-width="1.2" filter="url(#{filter_id})"/>'
        f'<text x="{tx:.1f}" y="{ty1:.1f}" text-anchor="middle" font-size="11" font-weight="700" fill="#0F172A">{html.escape(text)}</text>'
        f'{sub_svg}'
    )


def _resolve_coord(ref: Any, pt_coords: dict[str, tuple[float, float]]) -> tuple[float, float]:
    if isinstance(ref, str) and ref in pt_coords:
        return pt_coords[ref]
    return float(ref[0]), float(ref[1])


def render_map_svg(
    map_spec: dict[str, Any],
    idx: int,
    base_dir: Path | None = None,
    w: int = 736,
    h: int = 330,
) -> str:
    """Render one route map SVG with optional GeoJSON background or graticule fallback."""
    lon_min, lon_max, lat_min, lat_max = map_spec.get("bounds", [-125.0, 40.0, 15.0, 60.0])
    proj = make_projector(lon_min, lon_max, lat_min, lat_max, w, h)

    grid_lines: list[str] = []
    if map_spec.get("graticule", True):
        lon_step = 20 if (lon_max - lon_min) > 60 else 10
        lat_step = 10
        lon_start = math.ceil(lon_min / lon_step) * lon_step
        lat_start = math.ceil(lat_min / lat_step) * lat_step
        lon_v = lon_start
        while lon_v <= lon_max:
            gx, _ = proj(lon_v, (lat_min + lat_max) / 2.0)
            grid_lines.append(
                f'<line x1="{gx:.1f}" y1="0" x2="{gx:.1f}" y2="{h}" stroke="#E2E8F0" stroke-width="0.7" stroke-dasharray="3,3"/>'
            )
            lon_v += lon_step
        lat_v = lat_start
        while lat_v <= lat_max:
            _, gy = proj((lon_min + lon_max) / 2.0, lat_v)
            grid_lines.append(
                f'<line x1="0" y1="{gy:.1f}" x2="{w}" y2="{gy:.1f}" stroke="#E2E8F0" stroke-width="0.7" stroke-dasharray="3,3"/>'
            )
            lat_v += lat_step

    land_svg = ""
    geo_spec = map_spec.get("geojson")
    if geo_spec:
        gp = Path(geo_spec)
        if not gp.is_file() and base_dir is not None:
            gp = base_dir / geo_spec
        if gp.is_file():
            polys = geojson_paths(
                gp,
                proj,
                exclude_names=set(map_spec.get("exclude_names") or []),
                highlight_fills=map_spec.get("highlight_fills"),
                default_fill=map_spec.get("land_fill", "#EBF1F6"),
            )
            stroke = html.escape(map_spec.get("land_stroke", "#CBD5E1"))
            land_svg = "\n".join(
                f'<path d="{d}" fill="{html.escape(fill)}" stroke="{stroke}" stroke-width="0.85"/>'
                for d, fill in polys
            )

    points = map_spec.get("points") or []
    pt_coords: dict[str, tuple[float, float]] = {}
    for pt in points:
        if pt.get("id"):
            pt_coords[pt["id"]] = (float(pt["lon"]), float(pt["lat"]))

    markers: list[str] = []
    arc_paths: list[str] = []
    arc_pills: list[str] = []
    for a_i, arc in enumerate(map_spec.get("arcs") or []):
        c1 = _resolve_coord(arc["from"], pt_coords)
        c2 = _resolve_coord(arc["to"], pt_coords)
        color = arc.get("color", "#4F46E5")
        width = float(arc.get("width", 2.8))
        dy_curve = float(arc.get("dy_curve", 0.0))
        kind = arc.get("kind", "great_circle")
        pts = [c1, c2] if kind == "straight" else slerp_arc(*c1, *c2)
        d, mid = arc_svg_path(pts, proj, dy_curve=dy_curve)

        arrow = arc.get("arrow", "none")
        marker_attr = ""
        if arrow in ("end", "mid"):
            mid_id = f"arr-{idx}-{a_i}"
            markers.append(
                f'<marker id="{mid_id}" viewBox="0 0 10 10" refX="7" refY="5" '
                f'markerWidth="5" markerHeight="5" orient="auto-start-reverse">'
                f'<path d="M 0 1 L 10 5 L 0 9 z" fill="{html.escape(color)}"/></marker>'
            )
            marker_attr = f' marker-{arrow}="url(#{mid_id})"'

        dash_attr = ' stroke-dasharray="5,4"' if arc.get("dashed") else ""
        if arc.get("dasharray"):
            dash_attr = f' stroke-dasharray="{html.escape(str(arc["dasharray"]))}"'
        arc_paths.append(
            f'<path d="{d}" fill="none" stroke="{html.escape(color)}" stroke-width="{width}"'
            f'{dash_attr}{marker_attr} opacity="{arc.get("opacity", 0.92)}"/>'
        )
        if arc.get("label"):
            lx = mid[0] + float(arc.get("label_dx", 0.0))
            ly = mid[1] + float(arc.get("label_dy", -18.0))
            arc_pills.append(
                _pill_svg(
                    lx,
                    ly,
                    str(arc["label"]),
                    str(arc.get("sub") or ""),
                    str(arc.get("bg") or "#FFFFFF"),
                    str(arc.get("border") or color),
                    w,
                    h,
                    f"shadow-{idx}",
                    align=str(arc.get("label_align") or "middle"),
                )
            )

    pins: list[str] = []
    pt_pills: list[str] = []
    for pt in points:
        px, py = proj(float(pt["lon"]), float(pt["lat"]))
        color = str(pt.get("color") or "#0F172A")
        r = float(pt.get("r", 5.0))
        pins.append(
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{r + 2.5:.1f}" fill="#FFFFFF" opacity="0.92"/>'
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{r:.1f}" fill="{html.escape(color)}" stroke="#0F172A" stroke-width="1.2"/>'
        )
        if pt.get("label"):
            pt_pills.append(
                _pill_svg(
                    px + float(pt.get("dx", 0.0)),
                    py + float(pt.get("dy", -36.0)),
                    str(pt["label"]),
                    str(pt.get("sub") or ""),
                    str(pt.get("bg") or "#FFFFFF"),
                    str(pt.get("border") or color),
                    w,
                    h,
                    f"shadow-{idx}",
                    align=str(pt.get("align") or "middle"),
                )
            )

    return f"""
<svg viewBox="0 0 {w} {h}" width="100%" style="display:block;border-radius:10px;background:#F5F9FD;border:1px solid #E2E8F0;">
  <defs>
    <clipPath id="map-clip-{idx}"><rect x="0" y="0" width="{w}" height="{h}" rx="10"/></clipPath>
    <filter id="shadow-{idx}" x="-10%" y="-10%" width="120%" height="130%">
      <feDropShadow dx="0" dy="1" stdDeviation="1.5" flood-color="#0F172A" flood-opacity="0.12"/>
    </filter>
    {''.join(markers)}
  </defs>
  <g clip-path="url(#map-clip-{idx})">
    {''.join(grid_lines)}
    {land_svg}
    {''.join(arc_paths)}
    {''.join(pins)}
    {''.join(pt_pills)}
    {''.join(arc_pills)}
  </g>
</svg>"""


def render_calendar_html(cal_spec: dict[str, Any]) -> str:
    """Render accurate weekday-aligned calendar grids and optional constraint checklist."""
    months = cal_spec.get("months") or []
    checklist = cal_spec.get("checklist") or []
    month_blocks: list[str] = []

    for m_spec in months:
        year = int(m_spec["year"])
        month = int(m_spec["month"])
        week_start = (m_spec.get("week_start") or "sunday").lower()
        first_wd = 0 if week_start == "monday" else 6
        dows = (
            ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
            if first_wd == 0
            else ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
        )
        dow_hdr = "".join(f'<div class="dow">{d}</div>' for d in dows)
        cal = calendar.Calendar(firstweekday=first_wd)
        weeks = cal.monthdatescalendar(year, month)
        max_weeks = m_spec.get("max_weeks")
        if max_weeks:
            weeks = weeks[: int(max_weeks)]

        days_map = {str(k): v for k, v in (m_spec.get("days") or {}).items()}
        cells: list[str] = []
        for wk in weeks:
            for dt_obj in wk:
                if dt_obj.month != month:
                    cells.append(f'<div class="cell muted"><div class="num">{dt_obj.day}</div></div>')
                    continue
                meta = days_map.get(str(dt_obj.day), {})
                bg = meta.get("bg", "#F8FAFC")
                border = meta.get("border", "#E2E8F0")
                top = meta.get("top") or ""
                pill = meta.get("pill") or ""
                pill_bg = meta.get("pill_bg", "#E2E8F0")
                pill_fg = meta.get("pill_fg", "#334155")
                bar = meta.get("bar") or ""
                bar_bg = meta.get("bar_bg", "#0891B2")
                hl_cls = " hl" if meta.get("highlight") else ""

                top_tag = f'<span class="top-tag">{html.escape(str(top))}</span>' if top else ""
                pill_html = (
                    f'<div class="pill" style="background:{html.escape(pill_bg)};color:{html.escape(pill_fg)};">{html.escape(str(pill))}</div>'
                    if pill
                    else ""
                )
                bar_html = (
                    f'<div class="sub-bar" style="background:{html.escape(bar_bg)};">{html.escape(str(bar))}</div>'
                    if bar
                    else ""
                )
                cells.append(
                    f'<div class="cell{hl_cls}" style="background:{html.escape(bg)};border-color:{html.escape(border)};">'
                    f'<div class="cell-head"><span class="num">{dt_obj.day}</span>{top_tag}</div>'
                    f'{pill_html}{bar_html}'
                    f'</div>'
                )

        m_title = m_spec.get("title") or f"{calendar.month_name[month].upper()} {year}"
        month_blocks.append(
            f'<div class="cal-col">'
            f'<div class="cal-title">{html.escape(m_title)}</div>'
            f'<div class="cal-grid">{dow_hdr}{"".join(cells)}</div>'
            f'</div>'
        )

    cl_html = ""
    if checklist:
        cl_items = "".join(
            f'<div><span class="dot" style="background:{html.escape(str(it.get("color", "#4F46E5")))}"></span>'
            f'<b>{html.escape(str(it.get("label", "")))}</b> {html.escape(str(it.get("text", "")))}</div>'
            for it in checklist
        )
        cl_title = html.escape(str(cal_spec.get("checklist_title") or "Constraint Check"))
        cl_html = f'<div class="checklist-card"><div class="cl-hdr">{cl_title}</div><div class="cl-grid">{cl_items}</div></div>'

    if len(month_blocks) == 2 and cl_html:
        return (
            f'<div class="cal-wrap">'
            f'<div class="cal-left">{month_blocks[0]}</div>'
            f'<div class="cal-right">{month_blocks[1]}{cl_html}</div>'
            f'</div>'
        )
    cols = f"repeat({max(1, min(len(month_blocks), 3))}, 1fr)"
    return (
        f'<div class="cal-multi" style="grid-template-columns:{cols};">{"".join(month_blocks)}</div>'
        f'{cl_html}'
    )


def render_costs_svg(cost_spec: dict[str, Any], w: int = 736) -> str:
    """Render stacked horizontal comparison bars as responsive SVG."""
    rows = cost_spec.get("rows") or []
    legend = cost_spec.get("legend") or []
    footnote = cost_spec.get("footnote") or ""

    max_row_sum = max((sum(float(s["value"]) for s in r.get("segments", [])) for r in rows), default=100.0)
    max_val = float(cost_spec.get("max_value") or max(max_row_sum * 1.12, 1.0))

    left_pad = int(cost_spec.get("left_pad", 210))
    bar_max_w = int(cost_spec.get("bar_width", 325))
    row_h = 34
    top_y = 32 if legend else 12
    h = max(110, top_y + len(rows) * row_h + (22 if footnote else 8))

    leg_svg: list[str] = []
    lx = 12.0
    for item in legend:
        col = html.escape(str(item.get("color", "#4F46E5")))
        name = str(item.get("label", ""))
        leg_svg.append(f'<rect x="{lx:.1f}" y="6" width="10" height="10" rx="2" fill="{col}"/>')
        leg_svg.append(f'<text x="{lx + 14:.1f}" y="15" font-size="10.5" font-weight="600" fill="#475569">{html.escape(name)}</text>')
        lx += len(name) * 6.8 + 28

    bars: list[str] = []
    for idx, row in enumerate(rows):
        y = top_y + idx * row_h
        bars.append(
            f'<text x="{left_pad - 10}" y="{y + 15}" text-anchor="end" font-size="11.5" font-weight="700" fill="#1E293B">'
            f'{html.escape(str(row.get("label", "")))}</text>'
        )
        cx = float(left_pad)
        tot = 0.0
        for seg in row.get("segments") or []:
            val = float(seg["value"])
            tot += val
            sw = (val / max_val) * bar_max_w
            col = str(seg.get("color", "#4F46E5"))
            bars.append(
                f'<rect x="{cx:.1f}" y="{y + 2}" width="{max(sw - 1, 1):.1f}" height="20" rx="3" fill="{html.escape(col)}"/>'
            )
            lbl = str(seg.get("label", ""))
            if lbl and sw >= 48:
                tc = "#0F172A" if col.upper() in ("#CBD5E1", "#E2E8F0", "#22D3EE", "#FEF3C7") else "#FFFFFF"
                bars.append(
                    f'<text x="{cx + sw / 2:.1f}" y="{y + 15.5}" text-anchor="middle" font-size="9.5" font-weight="700" fill="{tc}">{html.escape(lbl)}</text>'
                )
            cx += sw
        end_x = left_pad + (tot / max_val) * bar_max_w + 8
        tot_lbl = str(row.get("total_label") or f"${tot:,.0f}")
        note = str(row.get("note") or "")
        bars.append(f'<text x="{end_x:.1f}" y="{y + 15.5}" font-size="12" font-weight="800" fill="#0F172A">{html.escape(tot_lbl)}</text>')
        if note:
            bars.append(f'<text x="{end_x + 58:.1f}" y="{y + 15.5}" font-size="10.5" font-weight="600" fill="#64748B">{html.escape(note)}</text>')

    foot_svg = (
        f'<text x="12" y="{h - 5}" font-size="9.5" fill="#64748B">{html.escape(footnote)}</text>'
        if footnote
        else ""
    )
    return f'<svg viewBox="0 0 {w} {h}" width="100%" style="display:block;">{"".join(leg_svg)}{"".join(bars)}{foot_svg}</svg>'


def _render_cell(cell: Any) -> str:
    if isinstance(cell, dict):
        if "badge" in cell:
            bg = html.escape(str(cell.get("bg", "#EEF2FF")))
            fg = html.escape(str(cell.get("fg", "#3730A3")))
            return f'<td><span class="badge" style="background:{bg};color:{fg}">{html.escape(str(cell["badge"]))}</span></td>'
        if "bold" in cell:
            return f'<td><b>{html.escape(str(cell["bold"]))}</b></td>'
        if "italic" in cell:
            return f'<td><i>{html.escape(str(cell["italic"]))}</i></td>'
        return f'<td>{html.escape(str(cell.get("text", "")))}</td>'
    return f'<td>{html.escape(str(cell))}</td>'


def render_table_html(tbl_spec: dict[str, Any]) -> str:
    """Render an HTML itinerary breakdown table."""
    cols = tbl_spec.get("columns") or []
    rows = tbl_spec.get("rows") or []
    th_html = "".join(f"<th>{html.escape(str(c))}</th>" for c in cols)
    tr_html = "".join(
        "<tr>" + "".join(_render_cell(c) for c in (r.get("cells") if isinstance(r, dict) else r)) + "</tr>"
        for r in rows
    )
    return (
        f'<table class="ref-table">'
        f'<thead><tr>{th_html}</tr></thead>'
        f'<tbody>{tr_html}</tbody>'
        f'</table>'
    )


def build_html(spec: dict[str, Any], base_dir: Path | None = None, width: int = 1600) -> str:
    """Build complete self-contained HTML infographic document from a trip spec."""
    title = html.escape(str(spec.get("title") or "TRAVEL ITINERARY"))
    subtitle = html.escape(str(spec.get("subtitle") or ""))
    kpis = spec.get("kpis") or []
    kpi_html = "".join(
        f'<div class="kpi{" accent" if k.get("accent") else ""}">'
        f'<div class="k-lbl">{html.escape(str(k.get("label", "")))}</div>'
        f'<div class="k-val">{html.escape(str(k.get("value", "")))}</div>'
        f'<div class="k-sub">{html.escape(str(k.get("sub", "")))}</div>'
        f'</div>'
        for k in kpis
    )

    sections: list[str] = []

    maps = spec.get("maps") or []
    if maps:
        is_single = len(maps) == 1
        map_w = 1496 if is_single else 736
        map_h = int(maps[0].get("height", 360 if is_single else 330)) if is_single else 330
        map_cards: list[str] = []
        for idx, m in enumerate(maps):
            svg = render_map_svg(m, idx, base_dir=base_dir, w=int(m.get("width", map_w)), h=int(m.get("height", map_h)))
            foots = "".join(f"<span>{html.escape(str(f))}</span>" for f in (m.get("footnotes") or []))
            foot_div = f'<div class="map-foot">{foots}</div>' if foots else ""
            map_cards.append(
                f'<div class="card">'
                f'<div class="card-hdr"><h2>{html.escape(str(m.get("title", f"Map {idx + 1}")))}</h2>'
                f'<span>{html.escape(str(m.get("subtitle", "")))}</span></div>'
                f'{svg}{foot_div}</div>'
            )
        if is_single:
            sections.extend(map_cards)
        else:
            sections.append(f'<div class="row2">{"".join(map_cards)}</div>')

    cal_spec = spec.get("calendar")
    if cal_spec and cal_spec.get("months"):
        sections.append(
            f'<div class="card">'
            f'<div class="card-hdr"><h2>{html.escape(str(cal_spec.get("title", "Calendar")))}</h2>'
            f'<span>{html.escape(str(cal_spec.get("subtitle", "")))}</span></div>'
            f'{render_calendar_html(cal_spec)}'
            f'</div>'
        )

    cost_spec = spec.get("costs")
    tbl_spec = spec.get("table")
    bottom_cards: list[str] = []
    if cost_spec and cost_spec.get("rows"):
        w_cost = 1496 if not (tbl_spec and tbl_spec.get("rows")) else 736
        bottom_cards.append(
            f'<div class="card">'
            f'<div class="card-hdr"><h2>{html.escape(str(cost_spec.get("title", "Cost Breakdown")))}</h2>'
            f'<span>{html.escape(str(cost_spec.get("subtitle", "")))}</span></div>'
            f'{render_costs_svg(cost_spec, w=w_cost)}</div>'
        )
    if tbl_spec and tbl_spec.get("rows"):
        bottom_cards.append(
            f'<div class="card">'
            f'<div class="card-hdr"><h2>{html.escape(str(tbl_spec.get("title", "Flight Breakdown")))}</h2>'
            f'<span>{html.escape(str(tbl_spec.get("subtitle", "")))}</span></div>'
            f'{render_table_html(tbl_spec)}</div>'
        )
    if len(bottom_cards) == 2:
        sections.append(f'<div class="row2">{"".join(bottom_cards)}</div>')
    elif bottom_cards:
        sections.extend(bottom_cards)

    poster_w = width - 40
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>{title}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: {width}px;
    background: #F1F5F9;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    color: #0F172A;
    font-variant-numeric: tabular-nums;
    padding: 20px;
  }}
  .poster {{
    width: {poster_w}px;
    background: #F8FAFC;
    border-radius: 16px;
    border: 1px solid #CBD5E1;
    overflow: hidden;
    box-shadow: 0 12px 32px rgba(15, 23, 42, 0.08);
  }}
  .banner {{
    background: linear-gradient(135deg, #0F172A 0%, #1E293B 100%);
    color: #F8FAFC;
    padding: 20px 26px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 16px;
  }}
  .banner h1 {{ font-size: 27px; font-weight: 800; letter-spacing: -0.02em; margin-bottom: 4px; }}
  .banner .sub {{ font-size: 13.5px; color: #CBD5E1; font-weight: 500; }}
  .kpis {{ display: flex; gap: 12px; }}
  .kpi {{
    background: rgba(255, 255, 255, 0.08);
    border: 1px solid rgba(255, 255, 255, 0.16);
    border-radius: 10px;
    padding: 10px 16px;
    min-width: 165px;
  }}
  .kpi.accent {{ background: rgba(79, 70, 229, 0.35); border-color: #818CF8; }}
  .kpi .k-lbl {{ font-size: 10.5px; font-weight: 700; color: #94A3B8; text-transform: uppercase; letter-spacing: 0.05em; }}
  .kpi .k-val {{ font-size: 24px; font-weight: 800; color: #FFFFFF; line-height: 1.15; margin-top: 2px; }}
  .kpi .k-sub {{ font-size: 11px; color: #CBD5E1; margin-top: 2px; }}
  .content {{ padding: 18px 22px 20px 22px; display: flex; flex-direction: column; gap: 16px; }}
  .row2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
  .card {{ background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 12px; padding: 14px 16px; }}
  .card-hdr {{ display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 10px; gap: 12px; }}
  .card-hdr h2 {{ font-size: 15.5px; font-weight: 800; color: #0F172A; }}
  .card-hdr span {{ font-size: 11.5px; font-weight: 600; color: #64748B; }}
  .map-foot {{ margin-top: 8px; display: flex; gap: 14px; flex-wrap: wrap; font-size: 11.5px; color: #334155; font-weight: 600; }}
  .cal-wrap {{ display: grid; grid-template-columns: 1.18fr 1fr; gap: 16px; align-items: start; }}
  .cal-multi {{ display: grid; gap: 16px; align-items: start; }}
  .cal-title {{ font-size: 13px; font-weight: 800; color: #334155; margin-bottom: 7px; letter-spacing: 0.04em; }}
  .cal-grid {{ display: grid; grid-template-columns: repeat(7, 1fr); gap: 5px; }}
  .dow {{ text-align: center; font-size: 11px; font-weight: 700; color: #64748B; padding-bottom: 2px; }}
  .cell {{
    min-height: 58px;
    border: 1.2px solid #E2E8F0;
    border-radius: 7px;
    padding: 4px 5px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }}
  .cell.muted {{ background: #F8FAFC; opacity: 0.42; }}
  .cell.hl {{ box-shadow: 0 0 0 1.5px #CA8A04 inset; }}
  .cell-head {{ display: flex; justify-content: space-between; align-items: center; }}
  .num {{ font-size: 12px; font-weight: 800; color: #0F172A; }}
  .top-tag {{ font-size: 8.8px; font-weight: 700; color: #475569; }}
  .pill {{ font-size: 9.8px; font-weight: 700; padding: 2px 4px; border-radius: 4px; text-align: center; line-height: 1.15; }}
  .sub-bar {{ font-size: 8.5px; font-weight: 700; color: #FFFFFF; border-radius: 3px; padding: 1px 4px; text-align: center; margin-top: 2px; }}
  .checklist-card {{ margin-top: 12px; background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 9px; padding: 11px 13px; }}
  .cl-hdr {{ font-size: 12px; font-weight: 800; color: #0F172A; margin-bottom: 8px; text-transform: uppercase; letter-spacing: 0.04em; }}
  .cl-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 7px 14px; font-size: 11.5px; color: #334155; }}
  .dot {{ display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; }}
  .ref-table {{ width: 100%; border-collapse: collapse; font-size: 11.5px; }}
  .ref-table th {{ text-align: left; font-size: 10.5px; color: #64748B; text-transform: uppercase; border-bottom: 1px solid #E2E8F0; padding: 4px 6px; }}
  .ref-table td {{ padding: 6px 6px; border-bottom: 1px solid #F1F5F9; vertical-align: middle; }}
  .badge {{ display: inline-block; padding: 2px 6px; border-radius: 4px; font-weight: 700; font-size: 10.5px; }}
</style>
</head>
<body>
<div class="poster" id="poster">
  <div class="banner">
    <div>
      <h1>{title}</h1>
      <div class="sub">{subtitle}</div>
    </div>
    <div class="kpis">{kpi_html}</div>
  </div>
  <div class="content">
    {''.join(sections)}
  </div>
</div>
</body>
</html>
"""


def render_png(
    html_text: str,
    out_png: Path,
    html_out: Path | None = None,
    width: int = 1600,
    scale: float = 2.0,
    chrome_bin: str | None = None,
) -> Path:
    """Write HTML and render a high-DPI PNG via headless Chrome."""
    chrome = find_chrome(chrome_bin)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    if html_out is not None:
        html_out.parent.mkdir(parents=True, exist_ok=True)
        target_html = html_out
    else:
        tmp_dir = tempfile.TemporaryDirectory()
        target_html = Path(tmp_dir.name) / "infographic.html"

    try:
        target_html.write_text(html_text)
        cmd = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            f"--window-size={width},2600",
            f"--force-device-scale-factor={scale}",
            f"--screenshot={out_png}",
            target_html.resolve().as_uri(),
        ]
        subprocess.run(cmd, check=True)
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()

    try:
        from PIL import Image, ImageChops

        im = Image.open(out_png).convert("RGB")
        bg = Image.new("RGB", im.size, (241, 245, 249))
        bbox = ImageChops.difference(im, bg).getbbox()
        if bbox:
            bottom = min(im.height, bbox[3] + 40)
            im = im.crop((0, 0, im.width, bottom))
            im.save(out_png)
        print(f"RENDERED {out_png} ({im.width}x{im.height}, {out_png.stat().st_size} bytes)")
    except ImportError:
        print(f"RENDERED {out_png} ({out_png.stat().st_size} bytes)")

    return out_png


def main() -> None:
    parser = argparse.ArgumentParser(description="Render a data-driven travel itinerary infographic")
    parser.add_argument("--spec", type=Path, required=True, help="Input trip infographic JSON spec")
    parser.add_argument("--out", type=Path, help="Output PNG path")
    parser.add_argument("--html-out", type=Path, default=None, help="Optional output HTML path")
    parser.add_argument("--html-only", action="store_true", help="Write HTML without launching headless Chrome")
    parser.add_argument("--width", type=int, default=1600)
    parser.add_argument("--scale", type=float, default=2.0)
    parser.add_argument("--chrome", default=None, help="Path to Chrome/Chromium executable")
    args = parser.parse_args()

    spec = json.loads(args.spec.read_text())
    html_text = build_html(spec, base_dir=args.spec.resolve().parent, width=args.width)

    if args.html_only:
        target = args.html_out or (args.out.with_suffix(".html") if args.out else args.spec.with_suffix(".html"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html_text)
        print(f"WROTE {target} ({target.stat().st_size} bytes)")
        return

    if not args.out:
        parser.error("--out is required unless --html-only is set")

    render_png(
        html_text,
        args.out,
        html_out=args.html_out,
        width=args.width,
        scale=args.scale,
        chrome_bin=args.chrome,
    )


if __name__ == "__main__":
    main()
