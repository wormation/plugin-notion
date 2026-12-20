use serde_json::{Value, json};
use std::cell::Cell;
use url::Url;
use wormation_plugin_sdk::guest_v3::{self as api, *};

const KIND: &str = "notion.pages";
const BASE: &str = "https://api.notion.com";
const LIMIT: u32 = 10 * 1024 * 1024;
const MAX_ITEMS: usize = 100_000;
const MAX_BYTES: usize = 16 * 1024 * 1024;
struct Notion;

impl api::exports::wormation::node::node::Guest for Notion {
    fn descriptors() -> Vec<Descriptor> {
        vec![Descriptor{kind:KIND.into(),display_name:"Notion".into(),category:"Integrations".into(),
            description:"Create, retrieve or search Notion pages.".into(),
            icon:"brand:notion".into(),inputs:vec!["main".into()],outputs:vec!["main".into()],
            dynamic_outputs:false,automatic_retry:true,requires:vec![Capability::Batch,Capability::Http,Capability::Expressions],
            config_schema:json!({"requiredHttpCredential":true,"httpBodyMiB":10,"fields":[
                {"name":"operation","label":"Operation","type":"select","default":"create","options":[
                    {"value":"create","label":"Create page"},{"value":"page","label":"Get page"},{"value":"search","label":"Search pages"}
                ],"runtimeExpression":false},
                {"name":"baseUrl","label":"API base URL","type":"string","default":BASE,"runtimeExpression":false},
                {"name":"page","label":"Page ID","type":"string","expression":true,"required":true,"showIf":{"operation":["page"]}},
                {"name":"query","label":"Query parameters","type":"keyValue","templateKeyValues":true,"expression":true},
                {"name":"body","label":"JSON payload","type":"code","expression":true,"default":"{}","showIf":{"operation":["create","search"]}},
                {"name":"useRawData","label":"Raw data (full response)","type":"boolean","widget":"checkbox",
                 "default":false,"runtimeExpression":false,"description":"Include status, headers and body in one item per request."}
            ]}).to_string()}]
    }
    fn output_ports(_: String, _: String) -> Vec<String> {
        vec!["main".into()]
    }
    fn execute(kind: String, ctx: Context) -> Result<NodeResult, NodeError> {
        if kind != KIND || ctx.resumed {
            return Err(NodeError::Config(
                "Expected a fresh Notion invocation".into(),
            ));
        }
        window(ctx, |operation, config, source| {
            let req = request(operation, config, |field| {
                serde_json::from_str(&host::render(field, source)?)
                    .map_err(|_| format!("Invalid {field}"))
            })?;
            host::http_fetch(&req)
        })
        .map(NodeResult::Output)
    }
}
api::export_v3!(Notion with_types_in api);

// The host keeps one component instance for all windows of a single execution.
thread_local! {
    static OUTPUT: Cell<Budget> = const { Cell::new(Budget::NEW) };
}

#[derive(Clone, Copy)]
struct Budget {
    items: usize,
    bytes: usize,
}

impl Budget {
    const NEW: Self = Self { items: 0, bytes: 2 }; // JSON array delimiters

    fn append(
        &mut self,
        rows: &mut Vec<Outcome>,
        source: Source,
        body: Value,
    ) -> Result<(), NodeError> {
        let values = match body {
            Value::Array(values) => values,
            Value::Null => vec![json!({})],
            value => vec![value],
        };
        if values.len() > MAX_ITEMS - self.items {
            return Err(NodeError::Execution(
                "Notion output exceeds 100,000 items".into(),
            ));
        }
        for value in values {
            let item = if value.is_object() {
                value.to_string()
            } else {
                format!("{{\"value\":{value}}}")
            };
            self.bytes += item.len() + usize::from(self.items != 0);
            if self.bytes > MAX_BYTES {
                return Err(NodeError::Execution("Notion output exceeds 16 MiB".into()));
            }
            self.items += 1;
            rows.push(Outcome::Item(OutputItem {
                port: "main".into(),
                item,
                origin: Some(source.clone()),
            }));
        }
        Ok(())
    }
}

fn window(
    ctx: Context,
    mut fetch: impl FnMut(Operation, &Value, &Source) -> Result<host::HttpResponse, String>,
) -> Result<Vec<Outcome>, NodeError> {
    let batch = ctx
        .batch
        .ok_or_else(|| NodeError::Config("Expected a batch window".into()))?;
    let config: Value = serde_json::from_str(&ctx.config)
        .map_err(|_| NodeError::Config("Invalid configuration".into()))?;
    let operation = validate(&config).map_err(NodeError::Config)?;
    let raw = match config.get("useRawData") {
        None => false,
        Some(Value::Bool(raw)) => *raw,
        _ => return Err(NodeError::Config("useRawData must be a boolean".into())),
    };
    let mut budget = if batch.offset == 0 {
        Budget::NEW
    } else {
        OUTPUT.get()
    };
    let mut rows = Vec::new();
    for port in ctx.inputs.iter().filter(|p| p.port == "main") {
        let items: Vec<serde::de::IgnoredAny> = serde_json::from_str(&port.items)
            .map_err(|_| NodeError::Config("Invalid input".into()))?;
        for index in 0..items.len() {
            let source = Source {
                port: "main".into(),
                index: batch.offset + index as u32,
            };
            match fetch(operation, &config, &source).and_then(|reply| response(reply, raw)) {
                Ok(body) => budget.append(&mut rows, source, body)?,
                Err(message) => {
                    rows.push(Outcome::Failure(ItemError {
                        origin: source,
                        message,
                    }));
                    if !ctx.collect_item_errors {
                        return Ok(rows);
                    }
                }
            }
        }
    }
    OUTPUT.set(budget);
    Ok(rows)
}

#[derive(Clone, Copy)]
enum Operation {
    Create,
    Page,
    Search,
}

fn validate(config: &Value) -> Result<Operation, String> {
    if config["baseUrl"]
        .as_str()
        .unwrap_or(BASE)
        .trim_end_matches('/')
        != BASE
    {
        return Err("Use https://api.notion.com for Notion".into());
    }
    match config["operation"].as_str().unwrap_or("create") {
        "page" if config["page"].as_str().is_none_or(str::is_empty) => Err("fill in `page`".into()),
        "page" => Ok(Operation::Page),
        "create" => Ok(Operation::Create),
        "search" => Ok(Operation::Search),
        _ => Err("select a supported operation".into()),
    }
}

fn text(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn request(
    operation: Operation,
    config: &Value,
    render: impl Fn(&str) -> Result<Value, String>,
) -> Result<host::HttpRequest, String> {
    let (method, path) = match operation {
        Operation::Create => ("POST", "/v1/pages"),
        Operation::Page => ("GET", "/v1/pages"),
        Operation::Search => ("POST", "/v1/search"),
    };
    let mut url = Url::parse(BASE).unwrap().join(path).unwrap();
    if matches!(operation, Operation::Page) {
        let value = text(&render("page")?);
        if matches!(value.as_str(), "" | "." | "..") {
            return Err("API path segments cannot be empty or dot segments".into());
        }
        url.path_segments_mut().unwrap().push(&value);
    }
    if let Some(raw) = config["query"].as_array() {
        let rendered = render("query")?;
        let pairs = rendered
            .as_array()
            .filter(|a| a.len() == raw.len())
            .ok_or("Invalid query pairs")?;
        for (original, pair) in raw.iter().zip(pairs) {
            if original["name"]
                .as_str()
                .is_some_and(|s| !s.trim().is_empty())
            {
                url.query_pairs_mut()
                    .append_pair(&text(&pair["name"]), &text(&pair["value"]));
            }
        }
    }
    let mut req = host::HttpRequest {
        url: url.into(),
        method: method.into(),
        headers: vec![("Notion-Version".into(), "2022-06-28".into())],
        body: None,
        timeout_ms: 30000,
        max_response_bytes: LIMIT,
    };
    if method == "POST" {
        let raw = if config["body"].is_string() {
            text(&render("body")?)
        } else {
            "{}".into()
        };
        let value: Value = if raw.trim().is_empty() {
            Value::Null
        } else {
            serde_json::from_str(&raw).map_err(|_| "body is not valid JSON")?
        };
        req.body = Some(value.to_string().into_bytes());
        req.headers
            .push(("content-type".into(), "application/json".into()));
    }
    Ok(req)
}

fn response(reply: host::HttpResponse, raw: bool) -> Result<Value, String> {
    let body: Value = if reply.body.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&reply.body).map_err(|_| "response is not valid JSON")?
    };
    if !(200..300).contains(&reply.status) {
        return Err(format!(
            "request failed with status {}: {}",
            reply.status,
            String::from_utf8_lossy(&reply.body)
                .chars()
                .take(500)
                .collect::<String>()
        ));
    }
    if !raw {
        return Ok(body);
    }
    let mut headers = std::collections::BTreeMap::<String, String>::new();
    for (name, value) in reply.headers {
        headers
            .entry(name)
            .and_modify(|previous| {
                previous.push_str(", ");
                previous.push_str(&value);
            })
            .or_insert(value);
    }
    let mut envelope = json!({"status":reply.status,"headers":headers});
    envelope["body"] = body;
    Ok(envelope)
}

#[cfg(test)]
mod tests {
    use super::*;
    use api::exports::wormation::node::node::Guest;

    fn context(config: Value, offset: u32, count: usize) -> Context {
        Context {
            run_id: "run".into(),
            node_id: "step".into(),
            config: config.to_string(),
            inputs: vec![PortItems {
                port: "main".into(),
                items: serde_json::to_string(&vec![json!({}); count]).unwrap(),
            }],
            batch: Some(BatchWindow { offset, total: 16 }),
            resumed: false,
            collect_item_errors: false,
        }
    }

    fn reply(body: Value) -> host::HttpResponse {
        host::HttpResponse {
            status: 200,
            headers: vec![("x".into(), "a".into()), ("x".into(), "b".into())],
            body: body.to_string().into_bytes(),
        }
    }

    fn item(row: &Outcome, index: u32) -> Value {
        let Outcome::Item(row) = row else {
            panic!("expected an item")
        };
        let origin = row.origin.as_ref().unwrap();
        assert_eq!(row.port, "main");
        assert_eq!(origin.port, "main");
        assert_eq!(origin.index, index);
        serde_json::from_str(&row.item).unwrap()
    }

    #[test]
    fn static_output_control_and_operation_visibility() {
        let descriptor = Notion::descriptors().pop().unwrap();
        let schema = wormation_plugin_sdk::forms::schema(
            serde_json::from_str(&descriptor.config_schema).unwrap(),
        )
        .unwrap();
        let fields = schema["fields"].as_array().unwrap();
        assert_eq!(
            fields
                .iter()
                .map(|f| f["name"].as_str().unwrap())
                .collect::<Vec<_>>(),
            [
                "operation",
                "baseUrl",
                "page",
                "query",
                "body",
                "useRawData"
            ]
        );
        assert_eq!(fields[2]["showIf"], json!({"operation":["page"]}));
        assert_eq!(
            fields[4]["showIf"],
            json!({"operation":["create","search"]})
        );
        assert_eq!(fields[5]["label"], "Raw data (full response)");
        assert_eq!(fields[5]["type"], "boolean");
        assert_eq!(fields[5]["widget"], "checkbox");
        assert_eq!(fields[5]["runtimeExpression"], false);
        assert_eq!(fields[5]["default"], false);
        for value in [json!("false"), json!(null), json!(1), json!([]), json!({})] {
            let ctx = context(json!({"useRawData":value}), 0, 1);
            assert!(matches!(
                window(ctx, |_, _, _| unreachable!()),
                Err(NodeError::Config(_))
            ));
        }
    }

    #[test]
    fn identifiers_are_single_segments() {
        let config = json!({"operation":"page","page":"My/a #1 %2F?","body":"{"});
        let req = request(validate(&config).unwrap(), &config, |key| {
            assert_eq!(key, "page");
            Ok(config[key].clone())
        })
        .unwrap();
        assert_eq!(
            req.url,
            "https://api.notion.com/v1/pages/My%2Fa%20%231%20%252F%3F"
        );
        assert!(req.body.is_none());
        for id in ["", ".", ".."] {
            assert!(request(Operation::Page, &config, |_| Ok(json!(id))).is_err());
        }
    }
    #[test]
    fn preserve_query_order_and_typed_payload() {
        let config = json!({"body":"{{ $json.data }}","query":[{"name":"filter_properties","value":"a"},{"name":"filter_properties","value":"b"}]});
        let req = request(Operation::Search, &config, |key| {
            Ok(if key == "body" {
                json!({"start_cursor":"a+b/="})
            } else {
                config[key].clone()
            })
        })
        .unwrap();
        assert_eq!(
            req.url,
            "https://api.notion.com/v1/search?filter_properties=a&filter_properties=b"
        );
        assert_eq!(req.body.unwrap(), br#"{"start_cursor":"a+b/="}"#);
    }
    #[test]
    fn defaults_and_invalid_config() {
        let config = json!({});
        let req = request(validate(&config).unwrap(), &config, |_| unreachable!()).unwrap();
        assert_eq!(req.method, "POST");
        assert_eq!(req.url, "https://api.notion.com/v1/pages");
        assert_eq!(req.body.unwrap(), b"{}");
        assert!(validate(&json!({"operation":"page"})).is_err());
        assert!(validate(&json!({"operation":"delete"})).is_err());
        assert!(validate(&json!({"baseUrl":"https://other.invalid"})).is_err());
    }
    #[test]
    fn exact_items_and_full_responses() {
        let record = json!({"id":7,"body":"note","headers":[],"status":"open"});
        let nested = json!({"items":[1,2],"next":"p"});
        let page = json!({"results":[],"has_more":true,"next_cursor":"next+2/="});
        for (body, expected) in [
            (record.clone(), json!([record])),
            (nested.clone(), json!([nested])),
            (page.clone(), json!([page])),
            (
                json!([{"id":1},2,null,[3],2]),
                json!([{"id":1},{"value":2},{"value":null},{"value":[3]},{"value":2}]),
            ),
            (json!([]), json!([])),
            (json!(null), json!([{}])),
            (json!(false), json!([{"value":false}])),
            (json!("ok"), json!([{"value":"ok"}])),
            (json!(""), json!([{"value":""}])),
        ] {
            for config in [
                json!({}),
                json!({"useRawData":false}),
                json!({"useRawData":true}),
            ] {
                let mut calls = 0;
                let rows = window(context(config.clone(), 0, 1), |_, _, _| {
                    calls += 1;
                    Ok(reply(body.clone()))
                })
                .unwrap();
                assert_eq!(calls, 1);
                let actual = rows.iter().map(|r| item(r, 0)).collect::<Vec<_>>();
                if config["useRawData"] == true {
                    assert_eq!(
                        json!(actual),
                        json!([{"status":200,"headers":{"x":"a, b"},"body":body}])
                    );
                } else {
                    assert_eq!(json!(actual), expected);
                }
            }
        }
    }

    #[test]
    fn mixed_counts_keep_original_sources_across_windows() {
        let run = |offset, count| {
            window(context(json!({}), offset, count), |_, _, source| {
                Ok(reply(match source.index {
                    1 => json!([1, 1]),
                    2 => json!({"id":2}),
                    15 => json!([15, 16]),
                    _ => json!([]),
                }))
            })
            .unwrap()
        };
        let rows = run(0, 15);
        assert_eq!(rows.len(), 3);
        assert_eq!(item(&rows[0], 1), json!({"value":1}));
        assert_eq!(item(&rows[1], 1), json!({"value":1}));
        assert_eq!(item(&rows[2], 2), json!({"id":2}));
        let rows = run(15, 1);
        assert_eq!(rows.len(), 2);
        assert_eq!(item(&rows[0], 15), json!({"value":15}));
        assert_eq!(item(&rows[1], 15), json!({"value":16}));
    }

    #[test]
    fn failed_creates_stop_or_collect_without_replay() {
        for collect in [false, true] {
            let mut ctx = context(json!({}), 0, 5);
            ctx.collect_item_errors = collect;
            let mut calls = Vec::new();
            let rows = window(ctx, |op, _, source| {
                assert!(matches!(op, Operation::Create));
                calls.push(source.index);
                match source.index {
                    0 => Err("lost reply".into()),
                    1 => Ok(host::HttpResponse {
                        status: 429,
                        ..reply(json!({"error":"rate"}))
                    }),
                    2 => Ok(host::HttpResponse {
                        body: b"{".to_vec(),
                        ..reply(json!(null))
                    }),
                    3 => Ok(host::HttpResponse {
                        status: 204,
                        body: vec![],
                        headers: vec![],
                    }),
                    _ => Ok(reply(json!({"id":"last"}))),
                }
            })
            .unwrap();
            assert_eq!(
                calls,
                if collect {
                    vec![0, 1, 2, 3, 4]
                } else {
                    vec![0]
                }
            );
            assert_eq!(rows.len(), calls.len());
            for (index, message) in ["lost reply", "status 429", "not valid JSON"]
                .iter()
                .enumerate()
                .take(rows.len())
            {
                let Outcome::Failure(error) = &rows[index] else {
                    panic!("expected failure")
                };
                assert_eq!(error.origin.port, "main");
                assert_eq!(error.origin.index, index as u32);
                assert!(error.message.contains(message));
            }
            if collect {
                assert_eq!(item(&rows[3], 3), json!({}));
                assert_eq!(item(&rows[4], 4), json!({"id":"last"}));
            }
        }
    }

    #[test]
    fn execution_limits_include_brackets_commas_and_escaped_utf8_across_windows() {
        let first = |value: &Value| {
            window(context(json!({}), 0, 15), |_, _, source| {
                Ok(reply(if source.index == 14 {
                    value.clone()
                } else {
                    json!([])
                }))
            })
            .unwrap()
        };
        let next = |value: &Value| {
            let mut ctx = context(json!({}), 15, 1);
            ctx.collect_item_errors = true;
            window(ctx, |_, _, _| Ok(reply(value.clone())))
        };
        assert_eq!(
            first(&Value::Array(vec![Value::Null; MAX_ITEMS - 1])).len(),
            MAX_ITEMS - 1
        );
        assert!(
            matches!(next(&json!([0,1])), Err(NodeError::Execution(e)) if e.contains("100,000"))
        );
        assert_eq!(next(&json!(1)).unwrap().len(), 1);

        let tail = json!({"value":"\n\"é"});
        let overhead = json!([{"value":""},{"value":""},tail]).to_string().len();
        let padding = "a".repeat((MAX_BYTES - overhead) / 2);
        let second = "b".repeat(MAX_BYTES - overhead - padding.len());
        let rows = window(context(json!({}), 0, 15), |_, _, source| {
            Ok(reply(match source.index {
                0 => json!(padding),
                1 => json!(second),
                _ => json!([]),
            }))
        })
        .unwrap();
        assert_eq!(rows.len(), 2);
        assert!(
            matches!(next(&json!("\n\"é!")), Err(NodeError::Execution(e)) if e.contains("16 MiB"))
        );
        assert_eq!(item(&next(&json!("\n\"é")).unwrap()[0], 15), tail);
        assert_eq!(first(&json!([1, 2])).len(), 2);
    }
}
