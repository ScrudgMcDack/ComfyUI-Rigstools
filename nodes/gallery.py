"""Gallery page and its API: /rigstools/gallery (the page), /rigstools/gallery/api/* (JSON, thumbnails, files).

Only pictures of the gallery folders are served. Changing the folder list is allowed from this computer only.
"""
import asyncio
import copy
import ipaddress
import json
import os
import random
import threading
from pathlib import Path

from ..core import logger
from ..core import gallery as G
from ..core import civitai_post as C
from ..core.image_meta import read_metadata
from ..core.prompt_graph import parameters_from_prompt
from ..core.settings import setting_on, setting_value, gallery_enabled

UI = Path(__file__).resolve().parent.parent / "gallery_ui"
TYPES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml"}


def _local(request):
    try:
        return ipaddress.ip_address((request.remote or "").split("%")[0]).is_loopback
    except ValueError:
        return False


def _files_allowed(request):
    """Deleting and moving files: from this computer, or from the network when Settings → Rigstools allows it."""
    return _local(request) or setting_on("Rigstools.Gallery.NetworkFileOps")


def _file_data(path):
    """Parameters text (rebuilt from the prompt when the file has none) and the workflow of a picture."""
    img, metadata = read_metadata(path)
    img.close()
    parameters = metadata.get("parameters") or ""
    if not parameters and metadata.get("prompt"):
        parameters = parameters_from_prompt(metadata["prompt"]) or ""
    workflow = metadata.get("workflow")
    if isinstance(workflow, str):
        try:
            workflow = json.loads(workflow)
        except ValueError:
            workflow = None
    return parameters, workflow


# "Again" is off for now (Ivan, 29.11.2026): the code stays, True brings it back (and AGAIN_ON in gallery.js)
AGAIN_ON = False
SEED_KEYS = ("seed", "noise_seed")


def _again_jobs(path, new_seed, count):
    """"Again": the ComfyUI prompt of a picture (the graph as the server runs it), count times, with new seeds or the
    same; and its workflow for the new pictures' data, its seed widgets changed the same way. None — no prompt."""
    img, metadata = read_metadata(path)
    img.close()
    prompt, workflow = metadata.get("prompt"), metadata.get("workflow")
    try:
        prompt = json.loads(prompt) if isinstance(prompt, str) else prompt
        workflow = json.loads(workflow) if isinstance(workflow, str) else workflow
    except ValueError:
        return None
    if not isinstance(prompt, dict) or not prompt:
        return None
    if not isinstance(workflow, dict):
        workflow = None
    jobs = []
    for _ in range(count):
        p, w = copy.deepcopy(prompt), copy.deepcopy(workflow)
        seeds = 0
        if new_seed:
            # every seed written in a node (not wired from another node) gets a new value; the same old value the same
            # new one, so a saver that keeps the seed for its metadata stays in step with the sampler
            new, nodes = {}, set()
            for nid, node in p.items():
                inputs = node.get("inputs") if isinstance(node, dict) else None
                for key in SEED_KEYS:
                    v = (inputs or {}).get(key)
                    if isinstance(v, int) and not isinstance(v, bool):
                        inputs[key] = new.setdefault(v, random.randint(1, 2 ** 50))
                        nodes.add(str(nid))
            seeds = len(new)
            for node in (w or {}).get("nodes") or []:
                vals = node.get("widgets_values") if isinstance(node, dict) else None
                if str(node.get("id")) in nodes and isinstance(vals, list):
                    for i, v in enumerate(vals):
                        if isinstance(v, int) and not isinstance(v, bool) and v in new:
                            vals[i] = new[v]
                            break
        jobs.append({"prompt": _clean(p), "workflow": _clean(w), "seeds": seeds})
    return jobs


def _clean(o):
    """NaN and Infinity (they happen in workflows) are not JSON: the browser would refuse the whole answer."""
    if isinstance(o, float) and (o != o or o in (float("inf"), float("-inf"))):
        return None
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def _dumps(o):
    return json.dumps(_clean(o), ensure_ascii=False, default=str)


def _browse(path):
    """{path, parent, dirs: [{name, path}], places: [{name, path}]}; path "" = the drives (Windows) or "/"."""
    import string
    places = [{"name": "home", "path": str(Path.home())}]
    try:
        import folder_paths
        places.append({"name": "output", "path": folder_paths.get_output_directory()})
    except Exception:
        pass
    drives = [f"{d}:\\" for d in string.ascii_uppercase if os.name == "nt" and os.path.isdir(f"{d}:\\")]
    places += [{"name": d, "path": d, "drive": True} for d in drives]
    if not path:
        if os.name == "nt":
            return {"path": "", "parent": None, "dirs": [{"name": d, "path": d} for d in drives], "places": places}
        path = "/"
    p = Path(os.path.expanduser(path))
    if not p.is_dir():
        raise ValueError("not_folder")
    p = p.resolve()
    dirs = []
    try:
        with os.scandir(p) as it:
            for e in it:
                if e.name.startswith((".", "$")) or e.name in ("System Volume Information", "__pycache__"):
                    continue
                try:
                    if not e.is_dir():
                        continue
                    if getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0) & 2:     # hidden on Windows
                        continue
                except OSError:
                    continue
                dirs.append({"name": e.name, "path": os.path.join(str(p), e.name)})
    except PermissionError:
        raise ValueError("no_access")
    dirs.sort(key=lambda d: d["name"].lower())
    parent = str(p.parent) if p.parent != p else ("" if os.name == "nt" else None)
    return {"path": str(p), "parent": parent, "dirs": dirs[:3000], "places": places}


def register_routes():
    try:
        from aiohttp import web
        from server import PromptServer
    except Exception:
        return
    routes = PromptServer.instance.routes

    async def run(fn, *args):
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    def query(request):
        q = {}
        for k, v in request.query.items():
            q.setdefault(k, []).append(v)
        return q

    @routes.get("/rigstools/gallery")
    async def page(request):
        if not gallery_enabled():
            ru = str(setting_value("Comfy.Locale", "en")).lower().startswith("ru")
            text = ("PicoTeka выключена: Настройки → Rigstools → PicoTeka." if ru else
                    "PicoTeka is turned off: Settings → Rigstools → PicoTeka.")
            return web.Response(text=f"<!doctype html><meta charset=utf-8><title>PicoTeka</title><body style='margin:0;"
                                     f"height:100vh;display:flex;align-items:center;justify-content:center;background:#0d0f14;"
                                     f"color:#8a8f9c;font:15px system-ui,sans-serif'>{text}</body>", content_type="text/html")
        return web.FileResponse(UI / "index.html", headers={"Cache-Control": "no-cache"})

    @routes.get("/rigstools/gallery/assets/{name}")
    async def asset(request):
        name = request.match_info["name"]
        p = (UI / name).resolve()
        if p.parent != UI or not p.is_file():
            return web.Response(status=404)
        return web.FileResponse(p, headers={"Cache-Control": "no-cache", "Content-Type": TYPES.get(p.suffix, "text/plain")})

    @routes.get("/rigstools/gallery/api/status")
    async def status(request):
        index, scanner = G.get()
        total = await run(lambda: index.db().execute("SELECT COUNT(*) FROM images").fetchone()[0])
        from ..core.settings import gallery_auto_scan
        return web.json_response({**scanner.status(), "indexed": total, "auto_scan": gallery_auto_scan()})

    @routes.post("/rigstools/gallery/api/scan")
    async def scan(request):
        """{report}: true from Rescan — the totals go to the log; the page's own refresh scans quietly."""
        try:
            report = bool((await request.json()).get("report"))
        except ValueError:
            report = False
        G.get()[1].start(report)
        return web.json_response({"ok": True})

    @routes.get("/rigstools/gallery/api/folders")
    async def folders(request):
        index, _ = G.get()
        return web.json_response(await run(G.folders, index))

    @routes.post("/rigstools/gallery/api/roots")
    async def roots(request):
        if not _local(request):
            return web.json_response({"error": "local_only"}, status=403)
        index, scanner = G.get()
        body = await request.json()
        try:
            if body.get("remove"):
                await run(index.remove_root, body["remove"])
            else:
                await run(index.add_root, body.get("path", ""), body.get("label"))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        scanner.start(True)
        return web.json_response(await run(G.folders, index))

    @routes.get("/rigstools/gallery/api/browse")
    async def browse(request):
        """The folders of this computer, for choosing a gallery folder (from this computer only, as adding one)."""
        if not _local(request):
            return web.json_response({"error": "local_only"}, status=403)
        try:
            return web.json_response(await run(_browse, request.query.get("path", "")))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)

    @routes.get("/rigstools/gallery/api/images")
    async def images(request):
        index, _ = G.get()
        q = query(request)
        try:
            offset = max(0, int(request.query.get("offset", 0)))
            limit = min(500, max(1, int(request.query.get("limit", 120))))
            return web.json_response(await run(G.list_images, index, q, offset, limit))
        except Exception as e:
            logger.warning(f"gallery list failed: {e}")
            return web.json_response({"error": str(e)}, status=400)

    @routes.get("/rigstools/gallery/api/facets")
    async def facets(request):
        index, _ = G.get()
        return web.json_response(await run(G.facets, index, query(request)))

    @routes.get("/rigstools/gallery/api/thumb/{id}")
    async def thumb(request):
        index, _ = G.get()
        try:
            p = await run(G.thumb, index, int(request.match_info["id"]), int(request.query.get("s", 384)))
        except Exception as e:
            logger.debug(f"gallery thumb failed: {e}")
            p = None
        if not p:
            return web.Response(status=404)
        return web.FileResponse(p, headers={"Cache-Control": "max-age=86400", "Content-Type": "image/webp"})

    @routes.get("/rigstools/gallery/api/file/{id}")
    async def file(request):
        index, _ = G.get()
        r = await run(lambda: index.db().execute("SELECT real_path FROM images WHERE id = ?",
                                                 (int(request.match_info["id"]),)).fetchone())
        if not r or not os.path.exists(r[0]):
            return web.Response(status=404)
        return web.FileResponse(r[0], headers={"Cache-Control": "no-cache"})

    @routes.get("/rigstools/gallery/api/meta/{id}")
    async def meta(request):
        """What is written in the file: the parameters text, the ComfyUI prompt and workflow (for the ⓘ dialog)."""
        index, _ = G.get()
        r = await run(lambda: index.db().execute("SELECT real_path FROM images WHERE id = ?",
                                                 (int(request.match_info["id"]),)).fetchone())
        if not r or not os.path.exists(r[0]):
            return web.Response(status=404)

        def work():
            img, metadata = read_metadata(r[0])
            img.close()
            return {"parameters": metadata.get("parameters") or "", "prompt": metadata.get("prompt"),
                    "workflow": metadata.get("workflow")}
        return web.json_response(await run(work), dumps=_dumps)

    async def body_ids(request):
        body = await request.json()
        return body, [int(i) for i in body.get("ids") or []]

    @routes.post("/rigstools/gallery/api/rate")
    async def rate(request):
        body, ids = await body_ids(request)
        if ids:
            await run(G.set_rating, G.get()[0], ids, body.get("rating", 0))
        return web.json_response({"ok": True})

    @routes.post("/rigstools/gallery/api/tags")
    async def tags(request):
        body, ids = await body_ids(request)
        if ids:
            await run(G.edit_tags, G.get()[0], ids, body.get("add") or [], body.get("remove") or [])
        return web.json_response(await run(G.all_tags, G.get()[0]))

    @routes.get("/rigstools/gallery/api/tags")
    async def tag_list(request):
        return web.json_response(await run(G.all_tags, G.get()[0]))

    @routes.post("/rigstools/gallery/api/tag")
    async def tag_edit(request):
        """{rename: old, to: new} or {delete: name}."""
        body = await request.json()
        index = G.get()[0]
        try:
            if body.get("delete"):
                await run(G.delete_tag, index, body["delete"])
            else:
                await run(G.rename_tag, index, body.get("rename", ""), body.get("to", ""))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(await run(G.all_tags, index))

    @routes.post("/rigstools/gallery/api/delete")
    async def delete(request):
        if not _files_allowed(request):
            return web.json_response({"error": "network_files"}, status=403)
        body, ids = await body_ids(request)
        try:
            done, errors = await run(G.delete_files, G.get()[0], ids, bool(body.get("permanent")))
        except ImportError:
            return web.json_response({"error": "no_send2trash"}, status=500)
        return web.json_response({"done": done, "errors": errors})

    @routes.post("/rigstools/gallery/api/move")
    async def move(request):
        if not _files_allowed(request):
            return web.json_response({"error": "network_files"}, status=403)
        body, ids = await body_ids(request)
        try:
            done, errors = await run(G.move_files, G.get()[0], ids, body.get("root", ""), body.get("folder", ""))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"done": done, "errors": errors})

    # ---- to Civitai: from this computer only; the key stays on the server
    @routes.get("/rigstools/gallery/api/civitai/status")
    async def civitai_status(request):
        return web.json_response({"enabled": C.enabled(), "key": bool(C.api_key()), "local": _local(request)})

    @routes.get("/rigstools/gallery/api/civitai/key")
    async def civitai_key(request):
        """Is there a key, where from, and what Civitai said about it (asked once per key; never the key itself)."""
        return web.json_response({**C.key_state(), **(await run(C.check_key)), "local": _local(request)})

    @routes.post("/rigstools/gallery/api/civitai/key")
    async def civitai_key_save(request):
        """{key} from the settings field ("" removes it) -> the state and the account name, or the error code."""
        if not _local(request):
            return web.json_response({"error": "not_local"}, status=403)
        body = await request.json()
        check = await run(C.save_key, str(body.get("key") or ""))
        return web.json_response({**C.key_state(), **check, "local": True})

    async def civitai_paths(ids):
        """[(id, path)] of the gallery ids, in their order; None when one of them is gone."""
        index = G.get()[0]
        marks = ",".join("?" * len(ids))
        rows = await run(lambda: index.db().execute(f"SELECT id, real_path FROM images WHERE id IN ({marks})",
                                                    ids).fetchall())
        paths = {r["id"]: r["real_path"] for r in rows}
        items = [(i, paths[i]) for i in ids if i in paths and os.path.exists(paths[i])]
        return items if len(items) == len(ids) else None

    def civitai_tag(index, post_id):
        """Sets the Tools and Techniques chosen in the post window on the pictures of a post that have a Civitai id and
        do not have them yet (what a picture already has stays). -> False when some failed (tried again later)."""
        ok = True
        for cid, want in G.civitai_untagged(index, post_id):
            try:
                C.tag_image(cid, want.get("tools") or [], want.get("techniques") or [])
                G.civitai_tagged(index, post_id, cid)
            except C.CivitaiError as e:
                ok = False
                G.civitai_tagged(index, post_id, cid, ok=False)
                logger.warning(f"PicoTeka → Civitai: Tools / Techniques of image {cid} not set ({e.code}): {e.detail}")
        return ok

    def civitai_published(index, post_id, found):
        """A published post whose answer had no picture ids: they come from the public API [(uuid, id, rating)]."""
        G.civitai_update_post(index, post_id, True)
        G.civitai_set_images(index, post_id, found)
        civitai_tag(index, post_id)

    def civitai_sync(index, post_id):
        """What Civitai says now about a post and its pictures: deleted, published, the ratings, the check of each
        picture; then the Tools and Techniques still to set."""
        info = C.post_info(post_id)
        if info and info.get("gone"):                  # deleted on the Civitai site: the pictures forget it
            G.civitai_forget_post(index, post_id)
            return
        if info:
            G.civitai_update_post(index, post_id, info["published"], info["published_at"], info["nsfw"])
        rows = G.civitai_post_rows(index, post_id)
        if info and info["published"] and any(not r["civitai_image_id"] for r in rows):
            G.civitai_set_images(index, post_id, C.post_images(post_id))
            rows = G.civitai_post_rows(index, post_id)
        for r in rows:
            if not r["civitai_image_id"]:
                continue
            ii = C.image_info(r["civitai_image_id"])
            if ii.get("gone"):                          # this picture was deleted on the site
                G.civitai_forget_image(index, post_id, r["civitai_image_id"])
            else:
                G.civitai_image_state(index, post_id, r["civitai_image_id"], ii["nsfw"], ii["ingestion"])
        civitai_tag(index, post_id)

    @routes.post("/rigstools/gallery/api/civitai/delete_image")
    async def civitai_delete_image(request):
        """{post, image (gallery id)} -> that picture is deleted from the post on Civitai; the last one of a post: the
        post is deleted (Civitai keeps an empty post). -> {ids}: the gallery pictures whose marks changed."""
        if not _local(request):
            return web.json_response({"error": "not_local"}, status=403)
        if not C.enabled():
            return web.json_response({"error": "disabled"}, status=403)
        body = await request.json()
        index, post_id, iid = G.get()[0], int(body.get("post") or 0), int(body.get("image") or 0)
        rows = await run(G.civitai_post_rows, index, post_id)
        row = next((r for r in rows if r["image_id"] == iid), None)
        if not row or not row["civitai_image_id"]:
            return web.json_response({"error": "no_id"}, status=400)
        try:
            if len(rows) == 1:
                await run(C.delete_post, post_id)
                return web.json_response({"ids": await run(G.civitai_forget_post, index, post_id), "post": True})
            await run(C.delete_image, row["civitai_image_id"])
        except C.CivitaiError as e:
            return web.json_response({"error": e.code, "detail": e.detail[:300]}, status=502)
        return web.json_response({"ids": await run(G.civitai_forget_image, index, post_id, row["civitai_image_id"])})

    @routes.post("/rigstools/gallery/api/civitai/delete")
    async def civitai_delete(request):
        """{post} -> the post is deleted on Civitai and forgotten here; -> {ids}: the gallery pictures that were in it."""
        if not _local(request):
            return web.json_response({"error": "not_local"}, status=403)
        if not C.enabled():
            return web.json_response({"error": "disabled"}, status=403)
        post_id = int((await request.json()).get("post") or 0)
        try:
            await run(C.delete_post, post_id)
        except C.CivitaiError as e:
            return web.json_response({"error": e.code, "detail": e.detail[:300]}, status=502)
        return web.json_response({"ids": await run(G.civitai_forget_post, G.get()[0], post_id)})

    @routes.get("/rigstools/gallery/api/civitai/lists")
    async def civitai_lists(request):
        """The Tools and Techniques Civitai knows (for the post window)."""
        try:
            return web.json_response(await run(C.tool_lists))
        except C.CivitaiError as e:
            return web.json_response({"error": e.code, "tools": [], "techniques": []})

    @routes.post("/rigstools/gallery/api/civitai/post")
    async def civitai_post(request):
        """{ids (in the post's order), title, detail, publish, keep_workflow, tools, techniques (Civitai ids)} -> {job}."""
        if not _local(request):
            return web.json_response({"error": "not_local"}, status=403)
        if not C.enabled():
            return web.json_response({"error": "disabled"}, status=403)
        if C.running():
            return web.json_response({"error": "busy", "job": C.running()}, status=409)
        body, ids = await body_ids(request)
        if not ids or len(ids) > C.MAX_PICTURES:
            return web.json_response({"error": "count"}, status=400)
        if not C.api_key():
            return web.json_response({"error": "no_key"}, status=400)
        items = await civitai_paths(ids)
        if not items:
            return web.json_response({"error": "gone"}, status=404)
        index = G.get()[0]
        want = {"tools": [int(x) for x in body.get("tools") or []],
                "techniques": [int(x) for x in body.get("techniques") or []]}
        job = C.start(items, str(body.get("title") or ""), str(body.get("detail") or ""), bool(body.get("publish")),
                      body.get("keep_workflow", True) is not False,
                      on_done=lambda post, url, images, published: G.civitai_add(index, post, url, images, published, want),
                      tools=want["tools"], techniques=want["techniques"],
                      on_published=lambda post, found: civitai_published(index, post, found),
                      on_ids=lambda post: civitai_tag(index, post))
        return web.json_response({"job": job})

    @routes.get("/rigstools/gallery/api/civitai/job/{id}")
    async def civitai_job(request):
        j = C.job(request.match_info["id"])
        return web.json_response(j) if j else web.json_response({"error": "gone"}, status=404)

    @routes.get("/rigstools/gallery/api/civitai/running")
    async def civitai_running(request):
        return web.json_response({"job": C.running()})

    @routes.post("/rigstools/gallery/api/civitai/precheck")
    async def civitai_precheck(request):
        """{ids, keep_workflow} -> {id: as is | png | webp | jpeg | too_big} for the pictures over the Civitai limit; the
        compressed copies stay in memory for the sending (the window asks for one picture at a time)."""
        body, ids = await body_ids(request)
        items = await civitai_paths(ids) or []
        keep = body.get("keep_workflow", True) is not False
        out = {}
        for i, path in items:
            if os.path.getsize(path) > C.LIMIT:
                out[i] = await run(C.precheck, path, keep)
        return web.json_response(out)

    @routes.post("/rigstools/gallery/api/civitai/forget")
    async def civitai_forget(request):
        """{ids}: the post window closed without sending — the copies compressed for it are not needed."""
        _, ids = await body_ids(request)
        items = await civitai_paths(ids) or []
        C.forget([path for _, path in items])
        return web.json_response({"ok": True})

    @routes.get("/rigstools/gallery/api/civitai/posts/{id}")
    async def civitai_posts(request):
        """The Civitai posts of a picture and its mark. With posting on, Civitai is asked again about them (see
        civitai_sync) — at most every 5 minutes a post, every 30 s with force=1 (a click on the mark)."""
        index, iid = G.get()[0], int(request.match_info["id"])
        every = 30 if request.query.get("force") else 300
        if C.enabled() and C.api_key():
            for post_id in await run(G.civitai_post_ids, index, iid):
                if not C.due(post_id, every):
                    continue
                try:
                    await run(civitai_sync, index, post_id)
                except C.CivitaiError:
                    continue
        posts = await run(G.civitai_posts, index, iid)
        return web.json_response({"posts": posts, "mark": await run(G.civitai_mark, index, iid)})

    # ---- to the open workflow: the gallery page -> this server -> the last active ComfyUI tab (as LoRA Manager)
    active = {"sid": None}

    @routes.post("/rigstools/gallery/api/active")
    async def set_active(request):
        active["sid"] = (await request.json()).get("client_id")
        return web.json_response({"ok": True})

    @routes.post("/rigstools/gallery/api/send")
    async def send(request):
        """{id, kind: image | params | workflow} -> the event "rigstools.gallery" in the ComfyUI tab."""
        server = PromptServer.instance
        if not server.sockets:
            return web.json_response({"error": "no_comfy"}, status=409)
        body = await request.json()
        index = G.get()[0]
        r = await run(lambda: index.db().execute("SELECT real_path, name FROM images WHERE id = ?",
                                                 (int(body.get("id", 0)),)).fetchone())
        if not r or not os.path.exists(r["real_path"]):
            return web.json_response({"error": "gone"}, status=404)
        kind = body.get("kind")
        msg = {"kind": kind, "name": r["name"]}
        if kind == "image":
            msg["image"] = await run(G.for_loader, index, int(body["id"]))
        else:
            parameters, workflow = await run(_file_data, r["real_path"])
            if kind == "params":
                msg["parameters"] = parameters
            elif kind == "workflow" and workflow:
                msg["workflow"] = _clean(workflow)      # NaN in the workflow would break the message in the ComfyUI tab
            else:
                return web.json_response({"error": "no_workflow"}, status=404)
        sid = active["sid"] if active["sid"] in server.sockets else list(server.sockets)[-1]
        await server.send_json("rigstools.gallery", msg, sid)
        return web.json_response({"ok": True})

    @routes.post("/rigstools/gallery/api/paths")
    async def paths(request):
        """{ids} -> {paths}: for Copy → File path. From this computer only: the paths on the disk stay off the network."""
        if not _local(request):
            return web.json_response({"error": "local_only"}, status=403)
        ids = [int(i) for i in (await request.json()).get("ids") or []][:1000]
        index = G.get()[0]
        rows = await run(lambda: index.db().execute(
            f"SELECT id, real_path FROM images WHERE id IN ({','.join('?' * len(ids)) or 'NULL'})", ids).fetchall())
        by = {r["id"]: r["real_path"] for r in rows}
        return web.json_response({"paths": [by[i] for i in ids if i in by]})

    @routes.post("/rigstools/gallery/api/again")
    async def again(request):
        """{ids, seed: new | same, count} -> {jobs: [{id, name, prompt, workflow, seeds}], skipped: [{id, name}]}: the
        page puts the jobs in the ComfyUI queue itself (POST /prompt), as the Queue button does."""
        if not AGAIN_ON:
            return web.json_response({"error": "off"}, status=404)
        body = await request.json()
        ids = [int(i) for i in body.get("ids") or []][:100]
        count = max(1, min(int(body.get("count") or 1), 32))
        new_seed = body.get("seed", "new") != "same"
        index = G.get()[0]
        jobs, skipped = [], []
        for i in ids:
            r = await run(lambda: index.db().execute("SELECT real_path, name FROM images WHERE id = ?", (i,)).fetchone())
            if not r or not os.path.exists(r["real_path"]):
                skipped.append({"id": i, "name": r["name"] if r else ""})
                continue
            got = await run(_again_jobs, r["real_path"], new_seed, count)
            if not got:
                skipped.append({"id": i, "name": r["name"]})
                continue
            jobs += [dict(j, id=i, name=r["name"]) for j in got]
        return web.json_response({"jobs": jobs, "skipped": skipped})

    # every finished run: scan, so new pictures show in the gallery. Not only the runs that report a picture in the
    # output folder: a save node may write to another connected folder or report nothing. The scan reads only new
    # and changed files, so a run that saved nothing costs a walk of the folders.
    queue = PromptServer.instance.prompt_queue
    task_done = queue.task_done

    def task_done_and_scan(item_id, history_result, *args, **kwargs):
        task_done(item_id, history_result, *args, **kwargs)
        G.get()[1].start()
    queue.task_done = task_done_and_scan

    # the first scan starts a few seconds after ComfyUI is up, so it does not slow the start
    threading.Timer(5.0, lambda: G.get()[1].start(True)).start()


register_routes()
