"""Replay the native HTTP adapter and installed guest against isolated transport."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import sys

ORIGIN = "https://api.notion.com"
TOKEN = "fixture-notion-sentinel"
NATIVE = "integration.notion"
ITEM = {"page": "cabb4c67-b3bd-47fe-ba8f-a14736db559e",
        "search": {"query": "Café & Co", "start_cursor": "itr+1/=", "page_size": 1},
        "data": {"parent": {"page_id": "parent"},
                 "properties": {"title": [{"type": "text", "text": {"content": "Café"}}]},
                 "children": [{"object": "block", "type": "paragraph", "paragraph": {
                     "rich_text": [{"type": "text", "text": {"content": "A & B"}}]}}]}}
PAGE = dict(operation="page", page="{{ $json.page }}", query=[
    dict(name="filter_properties", value="title"),
    dict(name="filter_properties", value="{{ $json.search.start_cursor }}")])
SEARCH = dict(operation="search", body="{{ $json.search }}")
CREATE = dict(operation="create", body="{{ $json.data }}")
RESULT = {"object": "page", "id": ITEM["page"], "properties": ITEM["data"]["properties"]}
BODY = {"object": "list", "results": [RESULT], "has_more": True, "next_cursor": "next+2/="}
LAST = {"object": "list", "results": [], "has_more": False, "next_cursor": None}
MIXED = [{"id": 1}, 2, None, [3], 2]
EXPANDED = [{"id": 1}, {"value": 2}, {"value": None}, {"value": [3]}, {"value": 2}]
PREVIOUS_SHA = "734374f9f37f58ec919af74b6d2fe3f90b614089cf222131e336be4072e03f8f"


def save_and_reopen(call, flow):
    saved = call("FlowService/SaveFlow", flow=flow, expectedDraftVersion=flow["draftVersion"])["flow"]
    reopened = call("FlowService/GetFlow", id=flow["id"])["flow"]
    assert reopened["draftVersion"] == saved["draftVersion"]
    assert reopened["nodes"] == saved["nodes"]
    return reopened


def run_draft(call, flow, node="out", items=None):
    run = call("RunService/StartRun", flowId=flow["id"], draft=flow,
               inputJson=json.dumps(items if items is not None else [ITEM]))["runId"]
    call("RunService/WatchRun", runId=run)
    result = call("RunService/GetNodeData", runId=run, nodeId=node, side="DATA_SIDE_OUTPUT")
    assert TOKEN not in json.dumps(result)
    return result


def downstream(call, flow, kind, config, fields):
    flow = flow.copy()
    start = next(n for n in flow["nodes"] if n["type"] == "trigger.start")
    output = dict(keepOnlySet=True, assignments=[
        dict(name=name, value="{{ $json." + key + " }}") for name, key in fields.items()])
    flow.update(nodes=[start, dict(id="read", type=kind, configJson=json.dumps(config)),
                       dict(id="out", type="core.set", configJson=json.dumps(output))],
                edges=[{"from":start["id"], "to":"read"}, {"from":"read", "to":"out"}])
    flow = save_and_reopen(call, flow)
    step = next(n for n in flow["nodes"] if n["id"] == "read")
    assert step["type"] == kind and json.loads(step["configJson"]) == config
    return flow


def smoke_modes(call, calls, flow_id, credential, kind):
    flow = call("FlowService/GetFlow", id=flow_id)["flow"]
    read = next(n for n in flow["nodes"] if n["id"] == "read")
    assert read["type"] == kind
    config = dict(json.loads(read["configJson"]), credential=credential)
    assert config["operation"] == "page" and "useRawData" not in config
    for raw in [False, True]:
        calls.clear()
        flow = downstream(call, flow, kind, dict(config, useRawData=raw),
                          {"page": "body.id" if raw else "id"})
        result = run_draft(call, flow)
        assert json.loads(result["itemsJson"]) == [{"page": ITEM["page"]}], result
        assert calls == [("GET", "/v1/pages/" + ITEM["page"], None, b"")]
    print("Imported Get smoke: saved, reopened and ran both modes", flush=True)


def upgrade(call, calls, previous, kind, credential):
    flow = call("FlowService/CreateFlow", name="Notion version upgrade")["flow"]
    config = dict(PAGE, credential=credential)
    old = downstream(call, flow, previous, config, {"page": "body.id"})
    original = old["draftVersion"]
    call("VersionService/PublishFlow", flowId=old["id"], expectedDraftVersion=original,
         expectedPublishedVersion=old.get("publishedVersion", "0"))
    calls.clear()
    assert json.loads(run_draft(call, old)["itemsJson"]) == [{"page": ITEM["page"]}]
    draft = downstream(call, old, kind, dict(config, useRawData=True), {"page": "body.id"})
    assert json.loads(run_draft(call, draft)["itemsJson"]) == [{"page": ITEM["page"]}]
    draft = downstream(call, draft, kind, dict(config, useRawData=False), {"page": "id"})
    assert draft["publishedVersion"] == original
    assert json.loads(run_draft(call, draft)["itemsJson"]) == [{"page": ITEM["page"]}]
    assert [c[0] for c in calls] == ["GET"] * 3
    restored = call("VersionService/RestoreVersion", flowId=draft["id"], version=original,
                    expectedDraftVersion=draft["draftVersion"])["flow"]
    assert restored["nodes"] == old["nodes"] and len(calls) == 3
    print("0.1.0 → 0.2.0 draft upgrade and rollback passed", flush=True)


def check(api, args):
    calls = []
    mode = "search"

    def respond(method, path, headers, raw):
        calls.append((method, path, headers.get("Content-Type"), raw))
        assert headers["x-fixture-origin"] == ORIGIN
        assert headers.get_all("Notion-Version") == ["2022-06-28"]
        if mode == "header":
            assert headers["X-Api-Key"] == TOKEN
        else:
            assert headers["Authorization"] == "Bearer " + TOKEN
        if mode == "lost":
            return None, None
        if mode == "mixed":
            return 200, MIXED
        if mode == "none":
            return 200, []
        if mode == "limit":
            # The last window would fit on its own, but not after 15 records.
            return 200, [0] * 100_000 if len(calls) == 16 else RESULT
        if mode == "windows":
            page = path.split("?")[0].split("/")[-1]
            if page == "15":
                return 200, [RESULT, RESULT]
            if page == "14":
                return 200, [RESULT]
            return 200, []
        if mode == "collect" and path.startswith("/v1/pages/missing?"):
            return 404, {"message": TOKEN}
        if mode == "cursor" and json.loads(raw)["start_cursor"] == BODY["next_cursor"]:
            return 200, LAST
        if mode == "unshared":
            return 404, {"code":"object_not_found", "message":TOKEN}
        if mode == "rate":
            return 429, {"code":"rate_limited", "message":TOKEN}, {"Retry-After":"1"}
        if mode == "invalid":
            return 200, b"not-json"
        if mode in ["boundary","oversize"]:
            return 200, json.dumps(BODY).encode().ljust(10*1024*1024 + int(mode == "oversize"))
        if mode == "empty":
            return 204, b""
        if mode == "echo":
            return 200, {"token":TOKEN}, {"X-Echo":TOKEN}
        return 200, BODY if path == "/v1/search" else RESULT, {"X-Request-Id":"fixture"}

    def account(call, origin=ORIGIN):
        return call("CredentialService/CreateCredential", name="Bearer "+origin, type="httpBearer",
                    fields=dict(origin=origin, token=TOKEN))["credential"]["id"]

    if args.migration:
        with api.tenant(respond) as call:
            rows = api.native_resume(call, NATIVE, dict(SEARCH, credential=account(call)), [ITEM])
            assert rows[0]["body"] == BODY
    with api.tenant(respond) as call:
        if args.previous_bundle:
            assert hashlib.sha256(args.previous_bundle.read_bytes()).hexdigest() == PREVIOUS_SHA
            previous = api.install(call, args.previous_bundle)
            old_kind, = previous["kinds"]
            old_activation = dict(package="notion", version=previous["version"], installation=previous["installation"],
                                  enabled=True, hosts=["api.notion.com"], allowCredential=True, acknowledgeUnsigned=True)
            call("PluginService/SetPluginActivation", **old_activation)
        plugin = api.install(call, args.bundle, "wormation/plugin-notion" if args.marketplace else None)
        kind, = plugin["kinds"]
        component = base64.b64decode(json.loads(args.bundle.read_bytes())["component"], validate=True)
        assert kind == "tenantpkg.notion.notion.pages@0.2.0:" + hashlib.sha256(component).hexdigest()
        activation = dict(package="notion", version=plugin["version"], installation=plugin["installation"],
                          enabled=True, hosts=["api.notion.com"], allowCredential=True, acknowledgeUnsigned=True)
        call("PluginService/SetPluginActivation", **activation)
        smoke = {"format":1, "variables":{}, "flows":[{
            "key":"32617257-45e8-470c-8059-0238cf96a4ad", "name":"Notion · get page",
            "credentials":[{"type":"httpBearer","name":"Notion smoke account"}],
            "settings":{"tags":["node-smoke-test"]},
            "definition":{"edges":[{"from":"start","to":"read"}],"nodes":[
                {"id":"start","type":"trigger.start","position":{"x":0,"y":0},"config":{}},
                {"id":"read","type":kind,"position":{"x":270,"y":0},
                 "config":{"operation":"page","credential":"rustmation:credential:0","page":"{{ $json.page }}"}}
            ]}}]}
        if not args.export_smoke:
            assert json.loads(Path("smoke.json").read_text()) == smoke
        flow_id, = call("VersionService/ImportBundle",bundleJson=json.dumps(smoke))["flowIds"]
        credential = account(call)
        wrong = account(call, "https://other.invalid")
        header = call("CredentialService/CreateCredential", name="Header", type="httpHeader",
                      fields=dict(origin=ORIGIN, header="X-Api-Key",value=TOKEN))["credential"]["id"]
        print(kind, hashlib.sha256(args.bundle.read_bytes()).hexdigest(), flush=True)
        for mode, config, count, ok in [
            ("page",PAGE,1,True), ("header",PAGE,1,True), ("search",SEARCH,1,True),
            ("segments",dict(PAGE,page="a/b%2Fb ?#"),1,True),
            ("create",CREATE,1,True), ("default",{},1,True),
            ("embedded",dict(SEARCH,body='{"query":"{{ $json.page }}"}'),1,True),
            ("missing",dict(operation="page"),0,False), ("dot",dict(PAGE,page=".."),0,False),
            ("malformed",dict(CREATE,body="{"),0,False), ("invalid",PAGE,1,False),
            ("unshared",PAGE,1,False), ("rate",SEARCH,1,False), ("empty",PAGE,1,True),
            ("wrong",PAGE,0,False), ("echo",PAGE,1,True),
            ("boundary",SEARCH,1,True), ("oversize",SEARCH,1,False), ("batch",PAGE,16,True),
            ("mixed",PAGE,1,True), ("none",PAGE,1,True), ("lost",CREATE,1,False),
            ("hidden",dict(PAGE,body="{"),1,True),
        ]:
            pair = []
            selected = {"header":header, "wrong":wrong}.get(mode, credential)
            for node in [NATIVE,kind]:
                calls.clear()
                settings = dict(config,credential=selected)
                if node == kind:
                    settings["useRawData"] = True
                inputs = [ITEM]*(16 if mode=="batch" else 1)
                result = api.run(call, node, settings, inputs)
                assert TOKEN not in json.dumps(result)
                assert len(calls)==count and result["status"]==("succeeded" if ok else "failed"), (
                    mode,node,len(calls),result.get("error"))
                rows = json.loads(result.get("itemsJson") or "[]")
                for row in rows:
                    row["headers"].pop("date",None)
                pair.append((calls.copy(),rows))
            assert pair[0]==pair[1],mode
            calls.clear()
            result = api.run(call, kind, dict(config, credential=selected), inputs)
            assert TOKEN not in json.dumps(result)
            assert calls == pair[0][0] and result["status"] == ("succeeded" if ok else "failed"), (mode, result)
            expected = {"mixed": EXPANDED, "none": [], "empty": [{}],
                        "echo": [{"token":"[redacted]"}]}.get(
                            mode, [BODY if config.get("operation") == "search" else RESULT] * len(inputs))
            assert json.loads(result.get("itemsJson") or "[]") == (expected if ok else []), (mode, result)
            if mode in ("create","default","search"):
                method,path,content_type,raw = calls[0]
                assert method == "POST" and content_type == "application/json"
                assert path == ("/v1/search" if mode == "search" else "/v1/pages")
                assert json.loads(raw) == {"create":ITEM["data"],"default":{},"search":ITEM["search"]}[mode]
                assert rows[0]["body"] == (BODY if mode == "search" else RESULT)
            if mode=="page":
                assert calls[0] == ("GET", "/v1/pages/" + ITEM["page"] +
                    "?filter_properties=title&filter_properties=itr%2B1%2F%3D", None, b"")
            if mode == "lost":
                assert calls[0][:3] == ("POST", "/v1/pages", "application/json")
                assert json.loads(calls[0][3]) == ITEM["data"]
            print(mode,count,"requests per implementation",flush=True)
        mode = "page"
        smoke_modes(call, calls, flow_id, credential, kind)
        if args.previous_bundle:
            upgrade(call, calls, old_kind, kind, credential)
        flow = call("FlowService/CreateFlow", name="Notion downstream")["flow"]
        for mode, config, inputs, expected in [
            ("create", CREATE, [ITEM], [{"page": ITEM["page"]}]),
            ("windows", PAGE, [dict(ITEM, page=str(i)) for i in range(16)], [{"page": ITEM["page"]}] * 3),
            ("none", PAGE, [ITEM], []),
        ]:
            calls.clear()
            flow = downstream(call, flow, kind, dict(config, credential=credential), {"page":"id"})
            result = run_draft(call, flow, items=inputs)
            assert len(calls) == len(inputs)
            assert result["status"] == ("succeeded" if expected else "skipped"), result
            assert json.loads(result.get("itemsJson") or "[]") == expected

        mode = "cursor"
        for node, prefix in [(NATIVE,"body."), (kind,"")]:
            calls.clear()
            flow = downstream(call, flow, node, dict(SEARCH, credential=credential),
                              {"page":prefix+"results[0].id", "cursor":prefix+"next_cursor",
                               "more":prefix+"has_more"})
            result = run_draft(call, flow)
            page, = json.loads(result["itemsJson"])
            assert page == {"page":ITEM["page"], "cursor":BODY["next_cursor"], "more":True}
            result = api.run(call, node, dict(SEARCH, credential=credential,
                             body='{"start_cursor":"{{ $json.cursor }}"}'), [page])
            last, = json.loads(result["itemsJson"])
            assert (last["body"] if prefix else last) == LAST
            assert [json.loads(c[3]) for c in calls] == [ITEM["search"], {"start_cursor": BODY["next_cursor"]}]

        mode = "limit"
        calls.clear()
        result = api.run(call, kind, dict(PAGE, credential=credential), [ITEM] * 17)
        assert result["status"] == "failed" and "100,000" in result["error"] and len(calls) == 16, result
        mode = "collect"
        inputs = [ITEM, dict(ITEM, page="missing"), ITEM]
        for collect in [False, True]:
            calls.clear()
            result = api.run(call, kind, dict(PAGE, credential=credential), inputs, collect=collect)
            assert TOKEN not in json.dumps(result)
            if collect:
                failure, = result["failures"]
                assert failure["item"] == inputs[1] and "404" in failure["error"]
                assert json.loads(result["itemsJson"]) == [RESULT, RESULT] and len(calls) == 3
            else:
                assert result["status"] == "failed" and len(calls) == 2
        calls.clear()
        result = api.run(call, kind, dict(CREATE, credential=credential, useRawData="false"), [ITEM])
        assert result["status"] == "failed" and not calls and "useRawData" in result["error"]
        print("Downstream counts, cursor, cross-window limit, stop/collect and invalid flag passed", flush=True)
        calls.clear()
        def withdraw():
            call("PluginService/SetPluginActivation",**dict(activation,allowCredential=False))
        result = api.resume_snapshot(call,kind,dict(CREATE,credential=credential),[ITEM],before_resume=withdraw)
        assert result["status"]=="failed" and not calls and TOKEN not in json.dumps(result)
        call("PluginService/SetPluginActivation",**activation)
        if args.migration:
            for selected, base, replacement, config in [
                (credential,ORIGIN,header,PAGE), (wrong,ORIGIN,wrong,PAGE),
                (credential,"https://other.invalid",credential,PAGE),
                (credential,ORIGIN,credential,dict(operation="page")),
            ]:
                flow=call("FlowService/CreateFlow",name="Notion blocker")["flow"]
                start,=flow["nodes"]
                flow.update(nodes=[start,dict(id="step",type=NATIVE,
                    configJson=json.dumps(dict(config,credential=selected,baseUrl=base)))],
                    edges=[{"from":start["id"],"to":"step"}])
                saved=call("FlowService/SaveFlow",flow=flow,expectedDraftVersion=flow["draftVersion"])["flow"]
                preview=call("FlowService/ReviewPluginReplacement",flowId=saved["id"],nodeId="step",
                             draftVersion=saved["draftVersion"],credentialId=replacement)
                assert preview["blockers"] and not preview.get("review")
            for config, selected in [(PAGE, credential),(CREATE, header),(SEARCH,credential)]:
                api.migration(call,[(NATIVE,selected),(old_kind,selected)],config,old_activation,
                              expected_note="Notion-Version 2022-06-28")
            assert not calls
        api.check_second_version(call, args.bundle, activation, flow_id)
        print("Saved smoke pin survived activation of a newer patch", flush=True)
        other=call("TeamService/CreateTenant",name="Second",slug="second")["tenantId"]
        call("TeamService/SwitchTenant",tenantId=other)
        assert not call("PluginService/ListPlugins").get("plugins")
        try:
            api.run(call,kind,dict(CREATE,credential=credential),[ITEM])
        except RuntimeError as err:
            assert TOKEN not in str(err)
        else:
            raise AssertionError("foreign Notion node unexpectedly admitted")
        assert not calls
        if args.export_smoke:
            args.export_smoke.write_text(json.dumps(smoke,ensure_ascii=False,indent=2)+"\n")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wormation",type=Path,default=Path("../../wormation"))
    parser.add_argument("--bundle",type=Path,default=Path("target/notion.wormation-plugin"))
    parser.add_argument("--export-smoke",type=Path)
    parser.add_argument("--previous-bundle",type=Path,help="Published 0.1.0 bundle for upgrade and rollback")
    parser.add_argument("--migration",action="store_true")
    parser.add_argument("--marketplace",action="store_true")
    args=parser.parse_args()
    if args.migration and not args.previous_bundle:
        parser.error("--migration requires --previous-bundle (the approved 0.1.0 catalog target)")
    sys.path.insert(0,str(args.wormation.resolve()/"crates/plugin-host/fixtures"))
    import integration
    check(integration,args)
