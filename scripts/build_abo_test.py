"""Build an ABO creative test: M new campaigns, each video in its own ad set with its own budget.

Each campaign is a fresh ABO campaign (no campaign budget). Every video gets its own ad set that
CLONES a source ad set's audience and placements, with its own daily budget and a scheduled start
time, holding exactly one ad. Videos are uploaded once (SU token — the only channel that can push
a large video file). Everything is created PAUSED; nothing spends until it is activated, and even
then not before start_time.

Spec JSON (path via ADBOT_AD_SPEC):
  mode            "check" (read-only: Drive access, source ad sets, copy present) or "build"
  budget_myr      daily budget per ad set (MYR)
  start_time      ISO start for every ad set, e.g. "2026-12-31T00:00:00+0800"
  regulation_id   verified advertiser/payer id for regional_regulation_identities (optional)
  extra_excluded  custom-audience ids to exclude on every ad set, on top of the source's
  videos[]        {key, drive_file_id, video_name, ad_name, headline, body|body_file}
  campaigns[]     {name, source_adset_id, adset_prefix | adset_name (fixed name for every ad set), videos:[key,...]}
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from adbot import build_1_1_10, media
from adbot.commands import drive_client, graph_client
from adbot.creative_groups import VIDEO, Asset, Unit
from adbot.drive_sync import DOWNLOAD_DIR
from adbot.settings import REPO_ROOT, load_settings

# Audience fields copied from the source ad set (read-only / derived keys dropped).
_KEEP = ("geo_locations", "age_min", "age_max", "age_range", "genders", "locales",
         "excluded_custom_audiences", "flexible_spec")
# Placements: copy the source's EFFECTIVE placements explicitly, so a source that excludes
# Audience Network (operator hand change) does not widen to Advantage+ placements on the clone.
_PLACEMENTS = {
    "effective_publisher_platforms": "publisher_platforms",
    "effective_facebook_positions": "facebook_positions",
    "effective_instagram_positions": "instagram_positions",
    "effective_messenger_positions": "messenger_positions",
    "effective_whatsapp_positions": "whatsapp_positions",
    "effective_threads_positions": "threads_positions",
    "effective_device_platforms": "device_platforms",
}


def _clone_targeting(graph, source_adset_id: str, extra_excluded: list[str]) -> dict:
    t = (graph.get_object(source_adset_id, "targeting") or {}).get("targeting", {}) or {}
    out = {k: t[k] for k in _KEEP if k in t}
    excl = [{"id": str(x["id"])} for x in out.get("excluded_custom_audiences", [])]
    have = {e["id"] for e in excl}
    excl += [{"id": str(i)} for i in extra_excluded if str(i) not in have]
    if excl:
        out["excluded_custom_audiences"] = excl
    for src, dst in _PLACEMENTS.items():
        if t.get(src):
            out[dst] = t[src]
    if "audience_network" in (out.get("publisher_platforms") or []):
        raise SystemExit(f"source {source_adset_id} runs Audience Network — refusing to clone it")
    aa = (t.get("targeting_automation") or {}).get("advantage_audience")
    out["targeting_automation"] = {"advantage_audience": 0 if aa == 0 else 1}
    return out


def _body(v: dict) -> str:
    bf = v.get("body_file")
    if bf:
        p = Path(bf)
        p = p if p.is_absolute() else REPO_ROOT / p
        return p.read_text(encoding="utf-8").strip()
    return (v.get("body") or "").strip()


def _check(spec, graph, drive) -> None:
    ok = True
    for v in spec["videos"]:
        try:
            meta = drive._svc.files().get(fileId=v["drive_file_id"], fields="id,name,size",
                                          supportsAllDrives=True).execute()
            print(f"[drive ok] {v['key']}: {meta.get('name')} ({int(meta.get('size', 0)) // 1_000_000} MB)")
        except Exception as e:  # noqa: BLE001 - report every file, then fail once
            ok = False
            print(f"[drive FAIL] {v['key']} {v['drive_file_id']}: {str(e)[:160]}")
        if not _body(v) or not v.get("headline"):
            print(f"[copy missing] {v['key']} (headline/body not filled yet)")
    for camp in spec["campaigns"]:
        t = _clone_targeting(graph, camp["source_adset_id"], spec.get("extra_excluded", []))
        print(f"[source ok] {camp['name']} <- {camp['source_adset_id']}: "
              f"age {t.get('age_min')}-{t.get('age_max')} · platforms {t.get('publisher_platforms')} "
              f"· excl {len(t.get('excluded_custom_audiences', []))} · videos {camp['videos']}")
    print("CHECK " + ("PASSED" if ok else "FAILED (share the Drive folder with the service account)"))
    if not ok:
        raise SystemExit(1)


def main() -> None:
    spec_path = Path(os.environ["ADBOT_AD_SPEC"])
    if not spec_path.is_absolute():
        spec_path = REPO_ROOT / spec_path
    spec = json.loads(spec_path.read_text(encoding="utf-8"))

    settings = load_settings()
    settings.meta.build.activate_after_build = False
    m = settings.meta
    graph = graph_client(settings)
    drive = drive_client(settings)
    account = m.account_path

    if spec.get("mode", "check") != "build":
        _check(spec, graph, drive)
        return

    missing = [v["key"] for v in spec["videos"] if not _body(v) or not v.get("headline")]
    if missing:
        raise SystemExit(f"copy missing for {missing} — fill headline/body before building")

    budget_cents = int(round(float(spec["budget_myr"]) * 100))
    start_time = spec["start_time"]
    reg = spec.get("regulation_id")

    # 1) Upload each video once; delete the local file straight after to keep the runner disk free.
    lib: dict = {}
    for v in spec["videos"]:
        asset = Asset(file_id=v["drive_file_id"], name=v.get("video_name", v["key"]), mime="video/mp4")
        unit = Unit(content_id=v["key"], kind=VIDEO, assets=[asset])
        target = Path(DOWNLOAD_DIR) / f"{asset.file_id}_{v['key']}.mp4"
        drive.download_file(asset.file_id, target)
        asset.local_path = str(target)
        media.sync_media(graph, settings, [unit], dry_run=False)  # sets asset.meta_id
        target.unlink(missing_ok=True)
        lib[v["key"]] = {
            "unit": unit,
            "thumb": graph.get_video_thumbnail(asset.meta_id),
            "caption": {"caption": _body(v), "headline": v["headline"], "name": v["ad_name"]},
        }
        print(f"[uploaded] {v['key']} -> video {asset.meta_id}")

    # 2) Campaign (ABO) -> one ad set per video (own budget + start time) -> one ad.
    results = []
    for camp in spec["campaigns"]:
        targeting = _clone_targeting(graph, camp["source_adset_id"], spec.get("extra_excluded", []))
        cid = graph.create_campaign(
            account, name=camp["name"], objective=m.objective, buying_type="AUCTION",
            status="PAUSED", special_ad_categories=m.special_ad_categories,
            is_adset_budget_sharing_enabled=False,
        )["id"]
        units = []
        for vkey in camp["videos"]:
            item = lib[vkey]
            fields = dict(
                campaign_id=cid, name=camp.get('adset_name') or f"{camp.get('adset_prefix', '')}{item['caption']['name']}",
                optimization_goal=m.optimization_goal, billing_event="IMPRESSIONS",
                bid_strategy="LOWEST_COST_WITHOUT_CAP", daily_budget=budget_cents,
                promoted_object=m.promoted_object, targeting=targeting,
                start_time=start_time, status="PAUSED",
            )
            if reg:
                fields["regional_regulation_identities"] = {
                    "universal_beneficiary": str(reg), "universal_payer": str(reg)}
            aid = graph.create_adset(account, **fields)["id"]
            cspec = build_1_1_10.creative_spec(settings, item["unit"], item["caption"],
                                               thumbnail_url=item["thumb"])
            cspec["name"] = f"{item['caption']['name']} | {vkey}"
            creative_id = graph.create_adcreative(account, **cspec)["id"]
            ad_id = graph.create_ad(
                account, name=item["caption"]["name"], adset_id=aid,
                creative={"creative_id": creative_id}, status="PAUSED",
                conversion_domain=m.conversion_domain_bare or None,
            )["id"]
            units.append({"video": vkey, "adset_id": aid, "ad_id": ad_id, "creative_id": creative_id})
            print(f"  adset {aid} · ad {ad_id} ({vkey}, creative {creative_id})")
        results.append({"name": camp["name"], "campaign_id": cid, "units": units})
        print(f"[campaign] {camp['name']} -> {cid}")

    print("DONE " + json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    main()
