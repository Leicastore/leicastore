# -*- coding: utf-8 -*-
"""
天诺影像 · 生成「单文件静态看板」

用途：把看板渲染成一个自包含的 HTML（CSS/JS/数据全部内联），
可以直接扔到任何静态托管上 —— 比如 GitHub Pages，不需要服务器。

用法：
    python zb_static.py                                  # 商场店 / 今年 -> public/index.html
    python zb_static.py --范围 全部 --时间 上月
    python zb_static.py --开始 2026-09-01 --结束 2026-09-30 --输出 public/index.html
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from pathlib import Path

import zbom_core as core
import zb_web as W
from zb_erp import ErpError, ZbErp

WEB_DIR = Path(__file__).resolve().parent / "web"


def _product_payload(cfg: dict, rows: list[dict], scope: str, fetched: str) -> dict | None:
    """产品分类（用本地缓存，不额外打 ERP）"""
    cache_path = core.BASE / "数据/缓存/合同产品明细.json"
    if not cache_path.exists():
        return None
    try:
        import zb_products as zp
        cache = zb_crypt.load_json(cache_path, default={}) or {}
        items = zp.classify_all(cache, rows, cfg)
        stores_cfg = cfg.get("门店", {}) or {}
        scope_stores = None
        if scope == "商场店":
            scope_stores = {n for n, s in stores_cfg.items()
                            if isinstance(s, dict) and (s.get("类型") or "") == "商场店"}
        ps = zp.summarize(items, scope_stores)
        ps["明细"] = [{k: it[k] for k in ("日期", "门店", "销售员", "htid", "品类", "系列",
                                          "型号", "品牌", "新旧", "数量", "金额", "产品名")}
                      for it in ps["明细"]]
        ps["scope"] = scope
        ps["fetchedAt"] = fetched
        ps["缓存合同数"] = len(cache)
        return ps
    except Exception as exc:                     # 产品分类失败不该拖垮整个看板
        print(f"  （产品分类跳过：{exc}）")
        return None


SNAP = Path(__file__).resolve().parent / "数据/缓存/看板快照.json"
FETCH_CACHE = Path(__file__).resolve().parent / "数据/缓存/历史取数"


def _cached_fetch(erp, e: dict, start: str, end: str, ttl_days: int = 7, cfg: dict | None = None):
    """给「历史区间」的取数加磁盘缓存。

    为什么：GitHub Actions 每次都是全新进程，内存缓存用不上。
    一次刷新要拉 5 段数据（当期 / 同比 / 环比 / 历史基准 / 型号基准）≈ 2900 条，
    每 10 分钟跑一次就是一天 41 万条 —— 对智邦的云端 ERP 是明显压力
    （之前并发猛拉把它的会话服务打挂过）。

    但同比、环比、两个基准**都是历史数据，已经定死了**，没必要每次重拉。
    所以只缓存「非当期」的区间，7 天失效一次。当期数据永远实时去拿。
    """
    def fetch(a, b):
        # 当期数据不缓存 —— 要的就是最新。
        # 注意 cfg 传 None：缓存和取数都要**原始数据**，口径在拿到之后再套，
        # 否则改了「业绩口径」开关，缓存里存的还是老口径，切不回来。
        if (a, b) == (start, end):
            return erp.contracts(a, b, page_size=int(e.get("每页条数") or 300), log=None)

        FETCH_CACHE.mkdir(parents=True, exist_ok=True)
        key = f"{a or 'x'}_{b or 'x'}.json".replace(":", "")
        p = FETCH_CACHE / key
        if p.exists():
            age_days = (_dt.datetime.now().timestamp() - p.stat().st_mtime) / 86400
            if age_days < ttl_days:
                try:
                    got = zb_crypt.load_json(p, default=None)
                    # 缓存里存的是未过滤的合同，这里补一道口径过滤。
                    # 顺便把「被排除的单」记下来，页面上才能显示「另有 N 单未计入」。
                    if cfg is not None:
                        import zb_erp as _e
                        got = _e._apply_status_filter(got, cfg, a, b)
                    return got
                except Exception:
                    pass
        rows = erp.contracts(a, b, page_size=int(e.get("每页条数") or 300), log=None)
        try:
            zb_crypt.save_json(p, rows)
        except Exception:
            pass
        if cfg is not None:
            import zb_erp as _e
            rows = _e._apply_status_filter(rows, cfg, a, b)
        return rows

    return fetch


def _render(payload: dict, out_file: Path, log=print, presets: dict | None = None,
            cfg: dict | None = None) -> Path:
    """把 payload 渲染成自包含的单文件 HTML"""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    # JSON 里的 "<" 必须转义，否则数据中出现 </script> 会提前闭合脚本标签
    def dump(o) -> str:
        return json.dumps(o, ensure_ascii=False, default=str).replace("<", "\\u003c")

    presets = presets or {}
    # 有「公网访问码」就把数据加密：页面源码里看不到任何业务数字，
    # 打开必须先输密码，浏览器本地解密。没有访问码就照旧明文（本地预览方便）。
    # 访问码优先取环境变量：config.json 会被提交到公开仓库，
    # 密码放里面等于把钥匙贴在门上。仓库里的值是空的，真密码在 GitHub Secret。
    import os as _os
    import zb_crypt as _zc0
    # 环境变量 → 本机密钥文件 → config.json（config 里一般是空的，因为要进公开仓库）
    pwd = (_os.environ.get("DASHBOARD_PASSWORD")
           or _zc0.cache_pwd()
           or ((cfg or {}).get("网页版") or {}).get("公网访问码") or "").strip()
    if pwd:
        import zb_crypt
        envelope = {"看板": payload, "区间": presets}
        # 真正加密数据的是派生出来的钥匙，不是总密码本身
        dkey = zb_crypt.data_key(pwd)
        # 六个区间全开之后页面会超过 1MB（今年/去年/全部的合同明细最占地方），
        # 手机上加载很慢。先 gzip 再加密，能小到 1/10 左右。
        import gzip as _gz
        # 除了当前这一个区间，其余区间写成单独文件，点的时候再取。
        # 六个区间全内嵌会让页面 214KB（gzip 108KB），国内打开十几秒；
        # 拆出去以后主页面只有 ~70KB，快很多。
        envelope = {"看板": payload, "区间": {}}
        _pdir = Path(out_file).parent / "p"
        _pdir.mkdir(parents=True, exist_ok=True)
        _lazy = []
        _i = 0
        for _nm, _pv in (presets or {}).items():
            if _pv is payload:
                envelope["区间"][_nm] = payload
                continue
            _i += 1
            _fname = f"{_i}.json"
            _sraw = json.dumps({"看板": _pv}, ensure_ascii=False, default=str).encode("utf-8")
            _sb = zb_crypt.encrypt_bytes(_gz.compress(_sraw, 6), dkey)
            _sb["z"] = 1
            (_pdir / _fname).write_text(json.dumps(_sb, ensure_ascii=False), encoding="utf-8")
            envelope["区间"][_nm] = {"_lazy": "p/" + _fname}
            _lazy.append(_nm)
        if _lazy:
            log(f"  其余区间按需加载: {', '.join(_lazy)}（p/*.json）")

        _raw = json.dumps(envelope, ensure_ascii=False, default=str).encode("utf-8")
        blob = zb_crypt.encrypt_bytes(_gz.compress(_raw, 6), dkey)
        blob["z"] = 1
        boot = ("<script>window.__STATIC__=1;window.__LOCKED__=1;window.__ENC__="
                + dump(blob) + ";")
        # 每人一个访问码：把数据钥匙按各自的码再包一份。
        # 页面拿到码先解出钥匙，再用钥匙解数据 —— 这样谁走了只作废他自己那条。
        try:
            import zb_codes
            keys = zb_codes.build_keys(zb_codes.load_table(), dkey)
            if keys:
                boot += "window.__KEYS__=" + dump(keys) + ";"
                log(f"  单独访问码 {len(keys)} 个")
            else:
                # 一个码都没有 → 退回"总密码当钥匙"，否则谁都进不去
                boot = boot.replace("<script>", "<script>", 1)
                log("  注意：访问码表是空的，暂时仍用总密码当钥匙")
        except Exception as exc:
            log(f"  （单独访问码读取失败，忽略：{exc}）")
        boot += "</script>"
        log(f"  数据已加密（密码 {len(pwd)} 位，密文 {len(blob['c']) / 1024:.0f} KB）")
    else:
        boot = "<script>window.__STATIC__=1;window.__DATA__=" + dump(payload) + ";"
        # 多区间：把每个预设的整份数据都嵌进来，前端切换时不用联网。
        if len(presets) > 1:
            boot += "window.__PRESETS__=" + dump(presets) + ";"
        boot += "</script>"

    # 明文时间戳：页面数据现在是密文，前端没法再靠 window.__DATA__ 比对新旧
    # （结果就是"数据快照 更新于 5 小时前"一直不自动刷新）。留一个明文的
    # fetchedAt，前端只用它判断"有没有新版本"。
    _stamp = str(payload.get("fetchedAt") or "")
    if boot.endswith("</script>"):
        boot = boot[:-len("</script>")] + "window.__UPDATED__=" + dump(_stamp) + ";</script>"

    html = html.replace('<link rel="stylesheet" href="style.css">',
                        "<style>\n" + css + "\n</style>")
    # 一个只有时间戳的小文件，前端检查更新时只取这个（不用反复下整个 200KB 页面）
    try:
        (Path(out_file).parent / "ver.txt").write_text(
            str(payload.get("fetchedAt") or ""), encoding="utf-8")
    except Exception:
        pass

    html = html.replace('<script src="app.js"></script>',
                        boot + "\n<script>\n" + js + "\n</script>")
    title = payload.get("title") or "门店业绩看板"
    html = html.replace("<title>商场店销售看板</title>", f"<title>{title}</title>")
    # 链接预览（微信/企业微信/飞书 抓的是 og:* 和 description）
    desc = ("商场店业绩看板 · " + (payload.get("range") or {}).get("start", "")
            + " ~ " + (payload.get("range") or {}).get("end", ""))
    og = (f'<meta name="description" content="{desc}">\n'
          f'<meta property="og:title" content="{title}">\n'
          f'<meta property="og:description" content="{desc}">\n'
          f'<meta property="og:type" content="website">')
    if "<meta name=\"description\"" not in html:
        html = html.replace("</title>", "</title>\n" + og, 1)

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(html, encoding="utf-8")
    log(f"  已生成 {out_file}  ({out_file.stat().st_size / 1024:.0f} KB)")
    return out_file


def build_offline(out_file: Path, log=print) -> Path:
    """不打 ERP，用仓库里存的上次快照生成页面。

    兜底用：GitHub 的服务器在境外，未必连得上国内 ERP。
    连不上时至少还能发布上次的数据，而不是让整站挂掉。
    """
    if not SNAP.exists():
        raise SystemExit(f"没有快照文件 {SNAP}，离线模式用不了")
    import zb_crypt as _zc7
    payload = _zc7.load_json(SNAP, default=None)
    if not payload:
        raise SystemExit(f"快照读不出来（{SNAP}）—— 可能需要 DASHBOARD_PASSWORD")
    log(f"  离线模式：用快照（{payload.get('fetchedAt') or '未知时间'}）")
    return _render(payload, out_file, log=log)


def build(cfg: dict, scope: str, start: str, end: str, out_file: Path, log=print,
          preset: str = "", extra: list[str] | None = None) -> Path:
    e = cfg.get("智邦ERP") or {}
    if not e.get("地址"):
        raise SystemExit("config.json 里「智邦ERP」没配好。")

    log("  登录 ERP ...")
    erp = ZbErp(e["地址"], e["账号"], e["密码"], e.get("串号") or "zb-static")

    erp.login(log=lambda *_: None)
    log(f"  取数 {start or '不限'} ~ {end or '不限'} ...")
    # 历史区间走磁盘缓存，当期数据永远实时拉
    fetch = _cached_fetch(erp, e, start, end, cfg=cfg)
    rows = fetch(start, end)
    log(f"    拿到 {len(rows)} 条合同")

    log("  取去年同期 / 上一周期 ...")
    compares = W.build_compares(cfg, start, end, scope, fetch)
    if compares.get("同比"):
        log(f"    {compares['同比标签']}：{compares['同比']['total']:,.2f} 元")

    # 用和在线看板**完全相同**的组装逻辑（W.build_payload）。
    # 之前这里自己写了一份，结果静态版一直停在旧逻辑 ——
    # 目标拆解、强制型号、官方价、整数台数全都没有。
    # DataService 只是为了拿到它的缓存和 product_stats（会去取基准区间）。
    svc = W.DataService(cfg)
    svc.fetch = lambda a, b, force=False, log=print: fetch(a, b)   # 复用已经登录的会话
    payload = W.build_payload(cfg, rows, scope, start, end, compares, svc, log=log)
    # 把实际用的是哪个预设（本月/今年…）带进页面，
    # 否则静态页顶部那个按钮会高亮错 —— 数据是本月，却亮着「今年」。
    payload["preset"] = preset or ""

    # 存一份快照，供离线兜底用
    try:
        SNAP.parent.mkdir(parents=True, exist_ok=True)
        import zb_crypt as _zc6
        _zc6.save_json(SNAP, payload)
        log(f"  快照已存（{SNAP.stat().st_size/1024:.0f} KB）")
    except Exception as exc:
        log(f"  （快照存不下：{exc}）")

    # ---- 其它区间也一起生成（上月/今年…），嵌进同一个页面 ----
    # 这些区间都是历史数据，_cached_fetch 会命中 7 天缓存，不会反复打 ERP。
    presets = {}
    if preset:
        presets[preset] = payload
    for name in (extra or []):
        if not name or name in presets:
            continue
        try:
            s2, e2 = W.resolve_range(name)
            log(f"  另取「{name}」（{s2} ~ {e2}）...")
            rows2 = fetch(s2, e2)
            cmp2 = W.build_compares(cfg, s2, e2, scope, fetch)
            p2 = W.build_payload(cfg, rows2, scope, s2, e2, cmp2, svc, log=log)
            p2["preset"] = name
            presets[name] = p2
            log(f"    「{name}」{len(rows2)} 条合同，已并入页面")
        except Exception as exc:
            log(f"    「{name}」取不到，跳过：{exc}")

    return _render(payload, out_file, log=log, presets=presets, cfg=cfg)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成单文件静态看板（给 GitHub Pages 等静态托管用）")
    ap.add_argument("--范围", default="", help="商场店 / 全部，默认取 config.json")
    ap.add_argument("--时间", default="", help="本月/上月/本季/今年/去年/全部")
    ap.add_argument("--开始", default="")
    ap.add_argument("--结束", default="")
    ap.add_argument("--输出", default="public/index.html", help="输出文件路径")
    ap.add_argument("--离线", action="store_true",
                    help="不打 ERP，用仓库里的快照生成（ERP 连不上时兜底）")
    args = ap.parse_args(argv)

    cfg = core.load_config()
    wc = cfg.get("网页版", {}) or {}

    scope = args.范围 or wc.get("默认看") or "商场店"
    # --时间 可以写「本月,上月」：第一个是打开时显示的，后面几个也一起生成
    wants = [x.strip() for x in (args.时间 or "").split(",") if x.strip()]
    if not wants:
        wants = [wc.get("默认时间") or "本月"]
    if args.开始 or args.结束:
        start, end = args.开始, args.结束
    else:
        start, end = W.resolve_range(wants[0])

    print("=" * 58)
    print("  生成静态看板" + ("（离线模式）" if args.离线 else ""))
    print("=" * 58)
    try:
        if args.离线:
            out = build_offline(Path(args.输出))
        else:
            out = build(cfg, scope, start, end, Path(args.输出),
                        preset=wants[0], extra=wants[1:])
    except ErpError as exc:
        print(f"\n  [X] ERP 出错：{exc}")
        return 2
    print("=" * 58)
    print(f"  完成：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
