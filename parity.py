"""Replay the native HTTP adapter and installed guest against isolated transport."""
import argparse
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


def downstream(api, call, node, credential):
    flow = call("FlowService/CreateFlow", name="Notion downstream")["flow"]
    start, = flow["nodes"]
    output = dict(keepOnlySet=True, assignments=[
        dict(name="page", value="{{ $json.body.results[0].id }}"),
        dict(name="cursor", value="{{ $json.body.next_cursor }}")])
    flow.update(nodes=[start, dict(id="read", type=node, configJson=json.dumps(dict(SEARCH, credential=credential))),
                       dict(id="out", type="core.set", configJson=json.dumps(output))],
                edges=[{"from":start["id"], "to":"read"}, {"from":"read", "to":"out"}])
    run = call("RunService/StartRun", flowId=flow["id"], draft=flow, inputJson=json.dumps([ITEM]))["runId"]
    call("RunService/WatchRun", runId=run)
    result = call("RunService/GetNodeData", runId=run, nodeId="out", side="DATA_SIDE_OUTPUT")
    assert json.loads(result["itemsJson"]) == [{"page":ITEM["page"], "cursor":BODY["next_cursor"]}], result.get("error")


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
        plugin = api.install(call, args.bundle, "wormation/plugin-notion" if args.marketplace else None)
        kind, = plugin["kinds"]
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
        if args.marketplace:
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
            ("boundary",SEARCH,1,True), ("oversize",SEARCH,1,False), ("batch",PAGE,16,True)
        ]:
            pair = []
            selected = {"header":header, "wrong":wrong}.get(mode, credential)
            for node in [NATIVE,kind]:
                calls.clear()
                result = api.run(call, node, dict(config,credential=selected), [ITEM]*(16 if mode=="batch" else 1))
                assert TOKEN not in json.dumps(result)
                assert len(calls)==count and result["status"]==("succeeded" if ok else "failed"), (
                    mode,node,len(calls),result.get("error"))
                rows = json.loads(result.get("itemsJson") or "[]")
                for row in rows:
                    row["headers"].pop("date",None)
                pair.append((calls.copy(),rows))
            assert pair[0]==pair[1],mode
            if mode in ("create","default","search"):
                method,path,content_type,raw = calls[0]
                assert method == "POST" and content_type == "application/json"
                assert path == ("/v1/search" if mode == "search" else "/v1/pages")
                assert json.loads(raw) == {"create":ITEM["data"],"default":{},"search":ITEM["search"]}[mode]
                assert rows[0]["body"] == (BODY if mode == "search" else RESULT)
            if mode=="page":
                assert calls[0] == ("GET", "/v1/pages/" + ITEM["page"] +
                    "?filter_properties=title&filter_properties=itr%2B1%2F%3D", None, b"")
            print(mode,count,"requests per implementation",flush=True)
        for node in [NATIVE,kind]:
            downstream(api,call,node,credential)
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
                api.migration(call,[(NATIVE,selected),(kind,selected)],config,activation,
                              expected_note="Notion-Version 2022-06-28")
            assert not calls
            api.check_second_version(call,args.bundle,activation,flow_id)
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
    parser.add_argument("--migration",action="store_true")
    parser.add_argument("--marketplace",action="store_true")
    args=parser.parse_args()
    sys.path.insert(0,str(args.wormation.resolve()/"crates/plugin-host/fixtures"))
    import integration
    check(integration,args)
