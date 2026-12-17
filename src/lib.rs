use serde_json::{Value, json};
use url::Url;
use wormation_plugin_sdk::guest_v3::{self as api, *};

const KIND: &str = "notion.pages";
const BASE: &str = "https://api.notion.com";
const LIMIT: u32 = 10 * 1024 * 1024;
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
                {"name":"page","label":"Page ID","type":"string","expression":true,"required":true,"showIf":{"field":"operation","values":["page"]}},
                {"name":"query","label":"Query parameters","type":"keyValue","templateKeyValues":true,"expression":true},
                {"name":"body","label":"JSON payload","type":"code","expression":true,"default":"{}","showIf":{"field":"operation","values":["create","search"]}}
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
        let batch = ctx
            .batch
            .ok_or_else(|| NodeError::Config("Expected a batch window".into()))?;
        let config: Value = serde_json::from_str(&ctx.config)
            .map_err(|_| NodeError::Config("Invalid configuration".into()))?;
        let operation = validate(&config).map_err(NodeError::Config)?;
        let mut rows = Vec::new();
        for port in ctx.inputs.iter().filter(|p| p.port == "main") {
            let items: Vec<serde::de::IgnoredAny> = serde_json::from_str(&port.items)
                .map_err(|_| NodeError::Config("Invalid input".into()))?;
            for index in 0..items.len() {
                let source = Source {
                    port: "main".into(),
                    index: batch.offset + index as u32,
                };
                let result = request(operation, &config, |field| {
                    serde_json::from_str(&host::render(field, &source)?)
                        .map_err(|_| format!("Invalid {field}"))
                })
                .and_then(|req| host::http_fetch(&req))
                .and_then(envelope);
                match result {
                    Ok(item) => rows.push(Outcome::Item(OutputItem {
                        port: "main".into(),
                        item,
                        origin: Some(source),
                    })),
                    Err(message) => {
                        rows.push(Outcome::Failure(ItemError {
                            origin: source,
                            message,
                        }));
                        if !ctx.collect_item_errors {
                            break;
                        }
                    }
                }
            }
        }
        Ok(NodeResult::Output(rows))
    }
}
api::export_v3!(Notion with_types_in api);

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

fn envelope(reply: host::HttpResponse) -> Result<String, String> {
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
    Ok(json!({"status":reply.status,"headers":headers,"body":body}).to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn identifiers_are_single_segments() {
        let config = json!({"operation":"page","page":"My/a #1 %2F?","body":"{"});
        let req = request(validate(&config).unwrap(), &config, |key| {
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
    fn preserve_cursor_and_repeated_headers() {
        let result = envelope(host::HttpResponse {
            status: 200,
            headers: vec![("x".into(), "a".into()), ("x".into(), "b".into())],
            body: br#"{"results":[{"id":"page1"}],"next_cursor":"next"}"#.to_vec(),
        })
        .unwrap();
        let item: Value = serde_json::from_str(&result).unwrap();
        assert_eq!(item["headers"]["x"], "a, b");
        assert_eq!(item["body"]["results"][0]["id"], "page1");
        assert_eq!(item["body"]["next_cursor"], "next");
    }
}
