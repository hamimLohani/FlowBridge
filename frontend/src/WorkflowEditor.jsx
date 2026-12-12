import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  addEdge,
  Background,
  BackgroundVariant,
  Controls,
  MiniMap,
  ReactFlow,
  useEdgesState,
  useNodesState,
  useReactFlow,
} from "@xyflow/react";
import {
  ArrowLeft,
  Bot,
  Braces,
  Check,
  CircleHelp,
  Clock3,
  Code2,
  Database,
  Download,
  GitBranch,
  GitFork,
  GitMerge,
  Globe2,
  Hourglass,
  LayoutGrid,
  ListTree,
  LoaderCircle,
  Mail,
  Pin,
  Play,
  Plus,
  PlugZap,
  Radio,
  Reply,
  Save,
  Search,
  Trash2,
  Workflow,
  X,
} from "lucide-react";
import { apiRequest, getErrorMessage } from "./api";
import WorkflowNode from "./WorkflowNode";

const nodeTypes = { workflowNode: WorkflowNode };
const nodeIcons = {
  manual_trigger: Play,
  webhook: Radio,
  schedule: Clock3,
  http_request: Globe2,
  data_processing: Braces,
  condition: GitBranch,
  switch: GitFork,
  merge: GitMerge,
  split_out: ListTree,
  wait: Hourglass,
  code: Code2,
  sql_query: Database,
  ai_agent: Bot,
  execute_workflow: Workflow,
  send_email: Mail,
  mcp_tool: PlugZap,
  respond_to_webhook: Reply,
};

function FitViewOnNodeCount({ count }) {
  const { fitView } = useReactFlow();

  useEffect(() => {
    if (!count) return undefined;
    const timer = window.setTimeout(() => {
      fitView({ padding: 0.15, maxZoom: 1.15 });
    }, 60);
    return () => window.clearTimeout(timer);
  }, [count, fitView]);

  return null;
}

function createId(prefix) {
  return `${prefix}_${crypto.randomUUID().replaceAll("-", "").slice(0, 12)}`;
}

function defaultForSchema(schema) {
  if (Object.hasOwn(schema, "default")) return schema.default;
  if (schema.type === "object") return {};
  if (schema.type === "array") return [];
  if (schema.type === "boolean") return false;
  if (schema.type === "integer" || schema.type === "number") return 0;
  if (schema.enum?.length) return schema.enum[0];
  if (schema.anyOf?.some((choice) => choice.type === "null")) return null;
  return "";
}

function defaultParams(spec) {
  return Object.fromEntries(
    Object.entries(spec.params_schema?.properties ?? {}).map(([key, schema]) => [
      key,
      defaultForSchema(schema),
    ]),
  );
}

function toFlowNodes(definition, catalog) {
  return definition.nodes.map((node) => {
    const spec = catalog.find((entry) => entry.type === node.type);
    return {
      id: node.id,
      type: "workflowNode",
      position: node.position ?? { x: 120, y: 120 },
      data: {
        nodeType: node.type,
        name: node.name,
        params: node.params ?? {},
        retry: node.retry ?? { max_attempts: 1, backoff_seconds: 2, backoff_multiplier: 2 },
        timeoutSeconds: node.timeout_seconds ?? 30,
        onError: node.on_error ?? "stop",
        pinnedData: Array.isArray(node.pinned_data) ? node.pinned_data : null,
        category: spec?.category ?? "action",
        spec,
      },
    };
  });
}

function toFlowEdges(definition) {
  return definition.edges.map((edge) => ({
    id: edge.id,
    source: edge.source,
    sourceHandle: edge.source_handle ?? "main",
    target: edge.target,
    targetHandle: edge.target_handle ?? "main",
    type: "smoothstep",
    animated: true,
  }));
}

function createDefinition(catalog) {
  const triggerSpec = catalog.find((entry) => entry.type === "manual_trigger");
  return {
    schema_version: 1,
    name: "Untitled workflow",
    description: "",
    nodes: [
      {
        id: "trigger",
        type: "manual_trigger",
        name: "Manual Trigger",
        params: defaultParams(triggerSpec ?? { params_schema: { properties: {} } }),
        position: { x: 340, y: 200 },
        retry: { max_attempts: 1, backoff_seconds: 2, backoff_multiplier: 2 },
        timeout_seconds: 30,
        on_error: "stop",
      },
    ],
    edges: [],
  };
}

function toDefinition(name, description, nodes, edges) {
  return {
    schema_version: 1,
    name: name.trim() || "Untitled workflow",
    description,
    nodes: nodes.map((node) => ({
      id: node.id,
      type: node.data.nodeType,
      name: node.data.name.trim() || node.data.spec?.label || node.data.nodeType,
      params: node.data.params,
      position: { x: node.position.x, y: node.position.y },
      retry: node.data.retry,
      timeout_seconds: node.data.timeoutSeconds,
      on_error: node.data.onError,
      ...(Array.isArray(node.data.pinnedData) ? { pinned_data: node.data.pinnedData } : {}),
    })),
    edges: edges.map((edge) => ({
      id: edge.id,
      source: edge.source,
      source_handle: edge.sourceHandle ?? "main",
      target: edge.target,
      target_handle: edge.targetHandle ?? "main",
    })),
  };
}

function ParamField({ name, schema, value, nodeType, onChange, onValidityChange }) {
  const label = name.replaceAll("_", " ");
  if (schema.enum) {
    return (
      <label className="field">
        <span>{label}</span>
        <select value={value ?? schema.default ?? schema.enum[0]} onChange={(event) => onChange(event.target.value)}>
          {schema.enum.map((option) => <option key={option} value={option}>{option}</option>)}
        </select>
      </label>
    );
  }
  if (schema.type === "boolean") {
    return (
      <label className="toggle-field">
        <span>{label}</span>
        <input type="checkbox" checked={Boolean(value)} onChange={(event) => onChange(event.target.checked)} />
      </label>
    );
  }
  if (
    schema.type === "object"
    || schema.type === "array"
    || ((nodeType === "http_request" || nodeType === "respond_to_webhook") && name === "body")
  ) {
    return (
      <JsonField
        name={name}
        label={label}
        value={value}
        isArray={schema.type === "array"}
        isAny={schema.type !== "object" && schema.type !== "array"}
        onChange={onChange}
        onValidityChange={onValidityChange}
      />
    );
  }
  if (!schema.type && nodeType === "condition") {
    return (
      <label className="field">
        <span>{label}</span>
        <input
          type="text"
          value={value ?? ""}
          placeholder={name === "left" ? "{{ item.amount }}" : "100"}
          onChange={(event) => {
            const text = event.target.value;
            try {
              onChange(JSON.parse(text));
            } catch {
              onChange(text);
            }
          }}
        />
        {schema.description && <small>{schema.description}</small>}
      </label>
    );
  }
  if (schema.type === "integer" || schema.type === "number") {
    return (
      <label className="field">
        <span>{label}</span>
        <input
          type="number"
          value={value ?? ""}
          min={schema.minimum}
          max={schema.maximum}
          step={schema.type === "integer" ? "1" : "any"}
          onChange={(event) => onChange(event.target.value === "" ? "" : Number(event.target.value))}
        />
      </label>
    );
  }
  return (
    <label className="field">
      <span>{label}</span>
      {name === "body" || name === "subject" || name === "code" || name === "query" || name === "prompt" || name === "system_prompt" ? (
        <textarea
          className={name === "code" || name === "query" ? "code-input" : undefined}
          spellCheck={name === "code" || name === "query" ? "false" : undefined}
          rows={name === "code" || name === "query" ? 7 : name === "body" ? 5 : 3}
          value={value ?? ""}
          onChange={(event) => onChange(event.target.value)}
        />
      ) : (
        <input
          type="text"
          value={value ?? ""}
          placeholder={schema.description?.includes("{{") ? "{{ item.value }}" : ""}
          onChange={(event) => onChange(event.target.value)}
        />
      )}
      {schema.description && <small>{schema.description}</small>}
    </label>
  );
}

function JsonField({ name, label, value, isArray, isAny, onChange, onValidityChange }) {
  const [draft, setDraft] = useState(() => JSON.stringify(value, null, 2));
  const [error, setError] = useState("");

  function validate(text) {
    setDraft(text);
    try {
      const parsed = JSON.parse(text);
      if (isArray && !Array.isArray(parsed)) throw new Error("Expected a JSON array.");
      if (!isArray && (parsed === null || Array.isArray(parsed) || typeof parsed !== "object")) {
        if (!isAny) throw new Error("Expected a JSON object.");
      }
      setError("");
      onValidityChange(name, false);
      onChange(parsed);
    } catch (parseError) {
      setError(parseError instanceof SyntaxError ? "Enter valid JSON." : parseError.message);
      onValidityChange(name, true);
    }
  }

  return (
    <label className={`field json-field ${error ? "has-error" : ""}`}>
      <span>{label} <small>JSON</small></span>
      <textarea
        className="code-input"
        spellCheck="false"
        rows={Math.min(7, Math.max(3, draft.split("\n").length))}
        value={draft}
        onChange={(event) => validate(event.target.value)}
      />
      {error && <small className="field-error">{error}</small>}
    </label>
  );
}

function schemaDefault(schema = {}) {
  if (schema.anyOf?.length) schema = schema.anyOf.find((candidate) => candidate.type !== "null") ?? schema.anyOf[0];
  if (schema.oneOf?.length) schema = schema.oneOf.find((candidate) => candidate.type !== "null") ?? schema.oneOf[0];
  if (Object.hasOwn(schema, "default")) return schema.default;
  if (schema.enum?.length) return schema.enum[0];
  if (schema.type === "object") {
    const required = new Set(schema.required ?? []);
    return Object.fromEntries(Object.entries(schema.properties ?? {}).filter(([key]) => required.has(key)).map(([key, value]) => [key, schemaDefault(value)]));
  }
  if (schema.type === "array") return [];
  if (schema.type === "boolean") return false;
  if (["integer", "number"].includes(schema.type)) return 0;
  return "";
}

function SchemaArgumentField({ name, schema = {}, value, onChange }) {
  if (schema.anyOf?.length) schema = schema.anyOf.find((candidate) => candidate.type !== "null") ?? schema.anyOf[0];
  if (schema.oneOf?.length) schema = schema.oneOf.find((candidate) => candidate.type !== "null") ?? schema.oneOf[0];
  const label = schema.title ?? name.replaceAll("_", " ");
  if (schema.enum) return <label className="field"><span>{label}</span><select value={JSON.stringify(value)} onChange={(event) => onChange(JSON.parse(event.target.value))}>{schema.enum.map((item, index) => <option key={index} value={JSON.stringify(item)}>{String(item)}</option>)}</select>{schema.description && <small>{schema.description}</small>}</label>;
  if (schema.type === "object") return <fieldset className="schema-object"><legend>{label}</legend>{schema.description && <small>{schema.description}</small>}{Object.entries(schema.properties ?? {}).map(([child, childSchema]) => <SchemaArgumentField key={child} name={child} schema={childSchema} value={value?.[child] ?? schemaDefault(childSchema)} onChange={(next) => onChange({ ...(value ?? {}), [child]: next })} />)}</fieldset>;
  if (schema.type === "array") return <div className="schema-array"><span>{label}</span>{schema.description && <small>{schema.description}</small>}{(Array.isArray(value) ? value : []).map((item, index) => <div className="schema-array-item" key={index}><SchemaArgumentField name={`${name} ${index + 1}`} schema={schema.items ?? {}} value={item} onChange={(next) => onChange(value.map((entry, itemIndex) => itemIndex === index ? next : entry))} /><button className="danger-quiet" type="button" onClick={() => onChange(value.filter((_, itemIndex) => itemIndex !== index))}>Remove</button></div>)}<button className="button secondary compact" type="button" onClick={() => onChange([...(Array.isArray(value) ? value : []), schemaDefault(schema.items ?? {})])}>Add item</button></div>;
  if (schema.type === "boolean") return <label className="toggle-field"><span>{label}</span><input type="checkbox" checked={Boolean(value)} onChange={(event) => onChange(event.target.checked)} /></label>;
  if (["integer", "number"].includes(schema.type)) return <label className="field"><span>{label}</span><input type="number" min={schema.minimum} max={schema.maximum} step={schema.type === "integer" ? 1 : "any"} value={value ?? ""} onChange={(event) => onChange(event.target.value === "" ? null : Number(event.target.value))} />{schema.description && <small>{schema.description}</small>}</label>;
  return <label className="field"><span>{label}</span>{schema.format === "textarea" || schema.description?.length > 100 ? <textarea rows={3} value={value ?? ""} onChange={(event) => onChange(event.target.value)} /> : <input type="text" value={value ?? ""} onChange={(event) => onChange(event.target.value)} />}{schema.description && <small>{schema.description}</small>}</label>;
}

function flattenSchemaFields(value, prefix = "item", out = [], depth = 0) {
  if (depth > 4 || value === null || value === undefined || typeof value !== "object") {
    return out;
  }
  if (Array.isArray(value)) {
    if (value.length > 0) {
      out.push({ path: `${prefix}[0]`, sample: value[0] });
      flattenSchemaFields(value[0], `${prefix}[0]`, out, depth + 1);
    }
    return out;
  }
  for (const [key, child] of Object.entries(value)) {
    if (!/^[A-Za-z_][A-Za-z0-9_-]*$/.test(key)) continue;
    const nextPath = `${prefix}.${key}`;
    out.push({ path: nextPath, sample: child });
    if (child && typeof child === "object") {
      flattenSchemaFields(child, nextPath, out, depth + 1);
    }
  }
  return out;
}

function NodeInspector({
  node,
  onUpdate,
  onDelete,
  invalidFields,
  onValidityChange,
  credentials,
  onManageCredentials,
  mcpServers,
  onManageMcpServers,
  workflowsList,
  currentWorkflowId,
  onCopyExpression,
  onTestStep,
  testingStep,
  nodeInput,
  nodeOutput,
  nodeError,
  nodeDuration,
}) {
  const spec = node.data.spec;
  const properties = spec?.params_schema?.properties ?? {};
  const selectedServer = mcpServers.find((server) => server.id === node.data.params.server_id);
  const selectedTool = selectedServer?.tools_cache?.find((tool) => tool.name === node.data.params.tool_name);
  const toolProperties = selectedTool?.input_schema?.properties ?? {};
  const hasToolProperties = Object.keys(toolProperties).length > 0;
  const [rawArgsMode, setRawArgsMode] = useState(false);
  const [tab, setTab] = useState("params");
  const [inputMode, setInputMode] = useState("schema");
  const [pinDraft, setPinDraft] = useState("");
  const [pinError, setPinError] = useState("");
  const lastFocusedRef = useRef(null);
  const showRawArgs = !hasToolProperties || rawArgsMode;

  useEffect(() => {
    setPinDraft(
      Array.isArray(node.data.pinnedData)
        ? JSON.stringify(node.data.pinnedData, null, 2)
        : "",
    );
    setPinError("");
  }, [node.id, node.data.pinnedData]);

  function handleExpressionPick(expr) {
    const target = lastFocusedRef.current;
    if (target && target.isConnected && !target.readOnly && !target.disabled && ["text", "textarea", "search", "url"].includes(target.type)) {
      const start = target.selectionStart ?? target.value.length;
      const end = target.selectionEnd ?? target.value.length;
      const next = `${target.value.slice(0, start)}${expr}${target.value.slice(end)}`;
      const proto = target.tagName === "TEXTAREA" ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
      if (setter) {
        setter.call(target, next);
        target.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }
    onCopyExpression(expr);
  }

  const inputItems = nodeInput?.items ?? [];
  const schemaFields = useMemo(
    () => (inputItems.length > 0 ? flattenSchemaFields(inputItems[0].data, "item") : []),
    [inputItems],
  );
  const outputEntries = Object.entries(nodeOutput ?? {});
  const firstHandleItems = outputEntries[0]?.[1]?.items ?? [];

  function pinCurrentOutput() {
    const items = firstHandleItems.map((entry) => entry.data);
    onUpdate({ pinnedData: items });
  }

  function applyPinDraft() {
    try {
      const parsed = JSON.parse(pinDraft);
      if (!Array.isArray(parsed) || parsed.some((entry) => entry === null || Array.isArray(entry) || typeof entry !== "object")) {
        throw new Error("Pinned data must be a JSON array of objects.");
      }
      setPinError("");
      onUpdate({ pinnedData: parsed });
    } catch (err) {
      setPinError(err instanceof SyntaxError ? "Enter valid JSON." : err.message);
    }
  }

  return (
    <aside
      className="inspector"
      onFocusCapture={(event) => {
        const el = event.target;
        if (el && (el.tagName === "TEXTAREA" || (el.tagName === "INPUT" && ["text", "url", "search"].includes(el.type)))) {
          lastFocusedRef.current = el;
        }
      }}
    >
      <div className="inspector-header">
        <div>
          <span className="panel-kicker">NODE SETTINGS</span>
          <h2>Configure node</h2>
        </div>
        <div className="inspector-actions">
          <button
            type="button"
            className="button secondary compact"
            onClick={() => onTestStep(node.id, () => setTab("output"))}
            disabled={testingStep}
            title="Execute up to this node"
          >
            {testingStep ? <LoaderCircle className="spin" size={13} /> : <Play size={12} fill="currentColor" />}
            <span>{testingStep ? "Testing…" : "Test step"}</span>
          </button>
          <button className="icon-button" aria-label="Close settings" onClick={() => onUpdate(null)}><X size={17} /></button>
        </div>
      </div>
      <div className="inspector-tabs" role="tablist">
        <button type="button" role="tab" aria-selected={tab === "params"} className={`inspector-tab ${tab === "params" ? "active" : ""}`} onClick={() => setTab("params")}>Parameters</button>
        <button type="button" role="tab" aria-selected={tab === "input"} className={`inspector-tab ${tab === "input" ? "active" : ""}`} onClick={() => setTab("input")}>Input ({inputItems.length})</button>
        <button type="button" role="tab" aria-selected={tab === "output"} className={`inspector-tab ${tab === "output" ? "active" : ""}`} onClick={() => setTab("output")}>
          Output{Array.isArray(node.data.pinnedData) ? " · Pinned" : ""}
        </button>
      </div>
      <div className="inspector-body">
        {tab === "input" && (
          <div>
            <div className="pin-toolbar">
              <span className="panel-kicker">UPSTREAM DATA</span>
              <button type="button" className="text-toggle" onClick={() => setInputMode((m) => m === "schema" ? "json" : "schema")}>
                {inputMode === "schema" ? "Raw JSON" : "Schema view"}
              </button>
            </div>
            {inputItems.length === 0 ? (
              <p className="muted-copy">No input captured yet. Run <strong>Test step</strong> on this node or an upstream node.</p>
            ) : inputMode === "schema" ? (
              <div className="schema-field-list">
                {schemaFields.length === 0 ? (
                  <p className="muted-copy">First item is empty.</p>
                ) : (
                  schemaFields.map((field) => (
                    <button
                      key={field.path}
                      type="button"
                      className="schema-field-row"
                      onClick={() => handleExpressionPick(`{{ ${field.path} }}`)}
                      title="Click to insert or copy expression"
                    >
                      <code>{`{{ ${field.path} }}`}</code>
                      <small>{typeof field.sample === "object" ? JSON.stringify(field.sample) : String(field.sample)}</small>
                    </button>
                  ))
                )}
              </div>
            ) : (
              <pre className="io-json-box">{JSON.stringify(inputItems.map((i) => i.data), null, 2)}</pre>
            )}
          </div>
        )}
        {tab === "output" && (
          <div>
            <div className="pin-toolbar">
              <span className="panel-kicker">
                OUTPUT {nodeDuration != null ? `· ${nodeDuration} ms` : ""}
              </span>
              <div className="inspector-actions">
                {firstHandleItems.length > 0 && !Array.isArray(node.data.pinnedData) && (
                  <button type="button" className="button secondary compact" onClick={pinCurrentOutput}>
                    <Pin size={12} /> <span>Pin output</span>
                  </button>
                )}
                {Array.isArray(node.data.pinnedData) ? (
                  <button type="button" className="danger-quiet" onClick={() => onUpdate({ pinnedData: null })}>Unpin</button>
                ) : (
                  <button type="button" className="text-toggle" onClick={() => onUpdate({ pinnedData: [{ sample: true }] })}>Pin JSON</button>
                )}
              </div>
            </div>
            {Array.isArray(node.data.pinnedData) && (
              <div style={{ marginBottom: 12 }}>
                <label className="field">
                  <span>Pinned items (JSON array)</span>
                  <textarea
                    className="code-input"
                    rows={5}
                    spellCheck="false"
                    value={pinDraft}
                    onChange={(event) => setPinDraft(event.target.value)}
                  />
                  {pinError && <small className="field-error">{pinError}</small>}
                </label>
                <button type="button" className="button secondary compact" onClick={applyPinDraft}>Apply pinned data</button>
              </div>
            )}
            {nodeError && (
              <div className="node-error" style={{ marginBottom: 10 }}>
                <div><strong>{nodeError.code}</strong><p>{nodeError.message}</p></div>
              </div>
            )}
            {outputEntries.length === 0 ? (
              <p className="muted-copy">No output recorded yet. Click <strong>Test step</strong> to execute up to this node.</p>
            ) : (
              outputEntries.map(([handle, env]) => (
                <div key={handle} style={{ marginBottom: 10 }}>
                  <div className="output-label"><span>HANDLE: {handle}</span><span>{(env.items ?? []).length} items</span></div>
                  <pre className="io-json-box">{JSON.stringify((env.items ?? []).map((i) => i.data), null, 2)}</pre>
                </div>
              ))
            )}
          </div>
        )}
        {tab === "params" && <>
        <div className="node-type-chip">
          <span className={`category-dot ${node.data.category}`} />
          {spec?.label ?? node.data.nodeType}
        </div>
        {node.data.validationError && <p className="inline-error">{node.data.validationError}</p>}
        <label className="field">
          <span>Node name</span>
          <input value={node.data.name} onChange={(event) => onUpdate({ name: event.target.value })} />
        </label>
        <div className="divider-label"><span>Parameters</span></div>
        {Object.entries(properties).map(([name, schema]) => (
          name === "credential_id" && node.data.nodeType === "http_request" ? <label className="field" key={name}>
            <span>HTTP authentication (optional)</span>
            <select value={node.data.params[name] ?? ""} onChange={(event) => onUpdate({ params: { ...node.data.params, [name]: event.target.value || null } })}>
              <option value="">None</option>
              {credentials.filter((credential) => ["http_bearer", "http_api_key", "http_basic", "http_header"].includes(credential.type)).map((credential) => (
                <option key={credential.id} value={credential.id}>{credential.name} ({credential.type.replace("http_", "")})</option>
              ))}
            </select>
            <button className="button secondary compact" type="button" onClick={() => onManageCredentials("http_bearer")}>Add HTTP credential</button>
          </label> : name === "credential_id" && node.data.nodeType === "sql_query" ? <label className="field" key={name}>
            <span>Postgres credential</span>
            <select value={node.data.params[name] ?? ""} onChange={(event) => onUpdate({ params: { ...node.data.params, [name]: event.target.value } })}>
              <option value="">Choose a credential</option>
              {credentials.filter((credential) => credential.type === "postgres").map((credential) => <option key={credential.id} value={credential.id}>{credential.name}</option>)}
            </select>
            <button className="button secondary compact" type="button" onClick={() => onManageCredentials("postgres")}>Add Postgres credential</button>
          </label> : name === "credential_id" && node.data.nodeType === "ai_agent" ? <label className="field" key={name}>
            <span>LLM credential</span>
            <select value={node.data.params[name] ?? ""} onChange={(event) => onUpdate({ params: { ...node.data.params, [name]: event.target.value } })}>
              <option value="">Choose a credential</option>
              {credentials.filter((credential) => credential.type === "llm").map((credential) => <option key={credential.id} value={credential.id}>{credential.name}</option>)}
            </select>
            <button className="button secondary compact" type="button" onClick={() => onManageCredentials("llm")}>Add LLM credential</button>
          </label> : node.data.nodeType === "ai_agent" && name === "server_ids" ? <div className="field" key={name}>
            <span>MCP tool servers</span>
            {mcpServers.length === 0 ? (
              <p className="muted-copy">No MCP servers connected.</p>
            ) : (
              mcpServers.map((server) => {
                const selected = Array.isArray(node.data.params.server_ids) && node.data.params.server_ids.includes(server.id);
                return (
                  <label className="toggle-field" key={server.id}>
                    <span>{server.name} ({server.tools_cache?.length ?? 0} tools)</span>
                    <input
                      type="checkbox"
                      checked={selected}
                      onChange={(event) => {
                        const prev = Array.isArray(node.data.params.server_ids) ? node.data.params.server_ids : [];
                        const next = event.target.checked
                          ? [...new Set([...prev, server.id])]
                          : prev.filter((id) => id !== server.id);
                        onUpdate({ params: { ...node.data.params, server_ids: next } });
                      }}
                    />
                  </label>
                );
              })
            )}
            <button className="button secondary compact" type="button" onClick={onManageMcpServers}>Manage MCP servers</button>
          </div> : node.data.nodeType === "execute_workflow" && name === "workflow_id" ? <label className="field" key={name}>
            <span>Target workflow</span>
            <select value={node.data.params[name] ?? ""} onChange={(event) => onUpdate({ params: { ...node.data.params, [name]: event.target.value } })}>
              <option value="">Choose a workflow</option>
              {workflowsList.filter((wf) => wf.id !== currentWorkflowId).map((wf) => (
                <option key={wf.id} value={wf.id}>{wf.name}</option>
              ))}
            </select>
          </label> : name === "credential_id" ? <label className="field" key={name}>
            <span>SMTP credential</span>
            <select value={node.data.params[name] ?? ""} onChange={(event) => onUpdate({ params: { ...node.data.params, [name]: event.target.value } })}>
              <option value="">Choose a credential</option>
              {credentials.filter((credential) => credential.type === "smtp").map((credential) => <option key={credential.id} value={credential.id}>{credential.name}</option>)}
            </select>
            <button className="button secondary compact" type="button" onClick={() => onManageCredentials("smtp")}>Manage email credentials</button>
          </label> : node.data.nodeType === "mcp_tool" && name === "server_id" ? <label className="field" key={name}>
            <span>MCP server</span><select value={node.data.params.server_id ?? ""} onChange={(event) => { const server = mcpServers.find((item) => item.id === event.target.value); const firstTool = server?.tools_cache?.[0]; onUpdate({ params: { ...node.data.params, server_id: event.target.value, tool_name: firstTool?.name ?? "", arguments: schemaDefault(firstTool?.input_schema ?? { type: "object", properties: {} }) } }); }}><option value="">Choose a server</option>{mcpServers.map((server) => <option key={server.id} value={server.id}>{server.name}</option>)}</select>
            <button className="button secondary compact" type="button" onClick={onManageMcpServers}>Manage MCP servers</button>
          </label> : node.data.nodeType === "mcp_tool" && name === "tool_name" ? <label className="field" key={name}>
            <span>MCP tool</span><select value={node.data.params.tool_name ?? ""} disabled={!selectedServer} onChange={(event) => { const tool = selectedServer?.tools_cache?.find((item) => item.name === event.target.value); onUpdate({ params: { ...node.data.params, tool_name: event.target.value, arguments: schemaDefault(tool?.input_schema ?? { type: "object", properties: {} }) } }); }}><option value="">Choose a tool</option>{(selectedServer?.tools_cache ?? []).map((tool) => <option key={tool.name} value={tool.name}>{tool.name}</option>)}</select>{selectedTool?.description && <small>{selectedTool.description}</small>}
          </label> : node.data.nodeType === "mcp_tool" && name === "arguments" ? null : <ParamField
            key={`${node.id}:${name}`}
            name={name}
            schema={schema}
            value={Object.hasOwn(node.data.params, name) ? node.data.params[name] : defaultForSchema(schema)}
            nodeType={node.data.nodeType}
            onChange={(value) => onUpdate({ params: { ...node.data.params, [name]: value } })}
            onValidityChange={(fieldName, invalid) => onValidityChange(`${node.id}:${fieldName}`, invalid)}
          />
        ))}
        {node.data.nodeType === "mcp_tool" && selectedTool && (
          <div className="tool-arguments">
            <div className="divider-label tool-args-header">
              <span>Tool arguments</span>
              {hasToolProperties && (
                <button
                  type="button"
                  className="text-toggle"
                  onClick={() => setRawArgsMode((current) => !current)}
                >
                  {rawArgsMode ? "Form view" : "Raw JSON"}
                </button>
              )}
            </div>
            {showRawArgs ? (
              <JsonField
                key={`${node.id}:${selectedServer?.id}:${selectedTool.name}:raw-args`}
                name="arguments"
                label="Arguments"
                value={node.data.params.arguments ?? {}}
                onChange={(parsed) => onUpdate({ params: { ...node.data.params, arguments: parsed } })}
                onValidityChange={(fieldName, invalid) => onValidityChange(`${node.id}:${fieldName}`, invalid)}
              />
            ) : (
              Object.entries(toolProperties).map(([argName, schema]) => (
                <SchemaArgumentField
                  key={`${selectedServer.id}:${selectedTool.name}:${argName}`}
                  name={argName}
                  schema={schema}
                  value={node.data.params.arguments?.[argName] ?? schemaDefault(schema)}
                  onChange={(value) => onUpdate({ params: { ...node.data.params, arguments: { ...(node.data.params.arguments ?? {}), [argName]: value } } })}
                />
              ))
            )}
          </div>
        )}
        {Object.keys(properties).length === 0 && <p className="muted-copy">This node has no configurable parameters.</p>}
        {node.data.category !== "trigger" && (
          <div className="expression-helper">
            <span className="expression-helper-label">Expressions (click to insert / copy)</span>
            <div className="expression-chips">
              {["{{ item }}", "{{ trigger }}", "{{ execution.id }}"].map((expr) => (
                <button key={expr} type="button" className="expression-chip" onClick={() => handleExpressionPick(expr)}>
                  {expr}
                </button>
              ))}
            </div>
          </div>
        )}
        <div className="divider-label"><span>Execution</span></div>
        <label className="field">
          <span>Timeout · seconds</span>
          <input
            type="number"
            min="1"
            max="3600"
            value={node.data.timeoutSeconds}
            onChange={(event) => onUpdate({ timeoutSeconds: Number(event.target.value) })}
          />
        </label>
        <label className="field">
          <span>On error</span>
          <select value={node.data.onError} onChange={(event) => onUpdate({ onError: event.target.value })}>
            <option value="stop">Stop workflow</option>
            <option value="continue">Continue workflow</option>
          </select>
        </label>
        <label className="field">
          <span>Maximum attempts</span>
          <input
            type="number"
            min="1"
            max="10"
            value={node.data.retry.max_attempts}
            onChange={(event) => onUpdate({ retry: { ...node.data.retry, max_attempts: Number(event.target.value) } })}
          />
        </label>
        {invalidFields.length > 0 && <p className="inline-error">Fix invalid JSON fields before saving.</p>}
        </>}
      </div>
      <div className="inspector-footer">
        <button className="danger-quiet" onClick={onDelete}><Trash2 size={15} /> Delete node</button>
      </div>
    </aside>
  );
}

export default function WorkflowEditor({ workflowId, onBack, onOpenRun, onWorkflowSaved }) {
  const [catalog, setCatalog] = useState([]);
  const [nodes, setNodes, onNodesChange] = useNodesState([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState([]);
  const [name, setName] = useState("Untitled workflow");
  const [description, setDescription] = useState("");
  const [record, setRecord] = useState(null);
  const [selectedId, setSelectedId] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [running, setRunning] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [notice, setNotice] = useState(null);
  const [jsonValidity, setJsonValidity] = useState({});
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [credentials, setCredentials] = useState([]);
  const [credentialDialog, setCredentialDialog] = useState(false);
  const [credentialForm, setCredentialForm] = useState({
    type: "smtp",
    name: "",
    host: "",
    port: "587",
    username: "",
    password: "",
    from_address: "",
    starttls: true,
    token: "",
    key: "",
    value: "",
    location: "header",
    headersJson: "{\n  \"X-API-Key\": \"\"\n}",
    dsn: "",
    database: "",
    provider: "openai",
    api_key: "",
    base_url: "",
  });
  const [credentialSaving, setCredentialSaving] = useState(false);
  const [workflowsList, setWorkflowsList] = useState([]);
  const [mcpServers, setMcpServers] = useState([]);
  const [mcpDialog, setMcpDialog] = useState(false);
  const [mcpSaving, setMcpSaving] = useState(false);
  const [mcpForm, setMcpForm] = useState({ name: "", url: "", transport: "streamable_http", bearer_token: "" });
  const [historyDialog, setHistoryDialog] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyItems, setHistoryItems] = useState([]);
  const [nodeSearch, setNodeSearch] = useState("");
  const [testingStep, setTestingStep] = useState(false);
  const [canvasRunning, setCanvasRunning] = useState(false);
  const [canvasRun, setCanvasRun] = useState({
    statuses: {},
    inputs: {},
    outputs: {},
    errors: {},
    durations: {},
  });
  const streamRef = useRef(null);

  useEffect(() => {
    let active = true;
    async function load() {
      setLoading(true);
      try {
        const [nodeCatalog, saved, credentialResponse, mcpResponse, workflowsResponse] = await Promise.all([
          apiRequest("/node-types"),
          workflowId === "new" ? Promise.resolve(null) : apiRequest(`/workflows/${workflowId}`),
          apiRequest("/credentials"),
          apiRequest("/mcp-servers"),
          apiRequest("/workflows?limit=100"),
        ]);
        if (!active) return;
        setCatalog(nodeCatalog);
        setCredentials(credentialResponse.items ?? []);
        setMcpServers(mcpResponse.items ?? []);
        setWorkflowsList(workflowsResponse.items ?? []);
        if (saved) {
          setRecord(saved);
          setName(saved.name);
          setDescription(saved.description ?? "");
          setNodes(toFlowNodes(saved.definition, nodeCatalog));
          setEdges(toFlowEdges(saved.definition));
        } else {
          const definition = createDefinition(nodeCatalog);
          setRecord(null);
          setName(definition.name);
          setDescription(definition.description);
          setNodes(toFlowNodes(definition, nodeCatalog));
          setEdges([]);
        }
        setDirty(false);
        setSelectedId(null);
        setCanvasRun({ statuses: {}, inputs: {}, outputs: {}, errors: {}, durations: {} });
      } catch (error) {
        if (active) setNotice({ kind: "error", text: getErrorMessage(error) });
      } finally {
        if (active) setLoading(false);
      }
    }
    load();
    return () => { active = false; };
  }, [workflowId, setEdges, setNodes]);

  useEffect(() => {
    if (!notice) return undefined;
    const timeout = window.setTimeout(() => setNotice(null), 6000);
    return () => window.clearTimeout(timeout);
  }, [notice]);

  useEffect(() => {
    if (!dirty) return undefined;
    const onBeforeUnload = (event) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [dirty]);

  useEffect(() => () => {
    if (streamRef.current) {
      streamRef.current.close();
      streamRef.current = null;
    }
  }, []);

  const selectedNode = nodes.find((node) => node.id === selectedId) ?? null;
  const invalidFields = Object.keys(jsonValidity).filter((key) => jsonValidity[key]);

  const displayNodes = useMemo(
    () => nodes.map((node) => ({
      ...node,
      data: {
        ...node.data,
        runStatus: canvasRun.statuses[node.id] ?? null,
        runDurationMs: canvasRun.durations[node.id] ?? null,
      },
    })),
    [nodes, canvasRun],
  );

  const displayEdges = useMemo(
    () => edges.map((edge) => {
      const sourceHandle = edge.sourceHandle ?? "main";
      const outEnv = canvasRun.outputs[edge.source]?.[sourceHandle];
      if (outEnv) {
        const count = (outEnv.items ?? []).length;
        return {
          ...edge,
          label: `${count} ${count === 1 ? "item" : "items"}`,
          labelStyle: { fill: "#047857", fontSize: 11, fontWeight: 700 },
          labelBgStyle: { fill: "#ecfdf5", stroke: "#a7f3d0", strokeWidth: 1 },
          labelBgPadding: [6, 3],
          labelBgBorderRadius: 6,
          style: { stroke: "#10b981", strokeWidth: 2 },
          animated: true,
        };
      }
      const srcStatus = canvasRun.statuses[edge.source];
      if (srcStatus === "success" || srcStatus === "skipped" || srcStatus === "failed") {
        return {
          ...edge,
          label: undefined,
          style: { stroke: "#cbd5e1", opacity: 0.45 },
          animated: false,
        };
      }
      return edge;
    }),
    [edges, canvasRun],
  );
  const filteredGroups = useMemo(() => {
    const q = nodeSearch.trim().toLowerCase();
    const order = ["trigger", "logic", "action", "integration"];
    return order.map((category) => ({
      category,
      entries: catalog.filter((entry) => (
        entry.category === category
        && (!q || entry.label.toLowerCase().includes(q) || entry.description.toLowerCase().includes(q) || entry.type.toLowerCase().includes(q))
      )),
    })).filter((group) => group.entries.length);
  }, [catalog, nodeSearch]);

  const markNodeChanges = useCallback((changes) => {
    const changeList = changes.toArray();
    onNodesChange(changes);
    if (changeList.some((change) => ["position", "add", "remove", "replace"].includes(change.type))) {
      setDirty(true);
    }
  }, [onNodesChange]);

  const markEdgeChanges = useCallback((changes) => {
    const changeList = changes.toArray();
    onEdgesChange(changes);
    if (changeList.some((change) => ["add", "remove", "replace"].includes(change.type))) {
      setDirty(true);
    }
  }, [onEdgesChange]);

  const onConnect = useCallback((connection) => {
    setEdges((current) => addEdge({
      ...connection,
      id: createId("edge"),
      sourceHandle: connection.sourceHandle ?? "main",
      targetHandle: "main",
      type: "smoothstep",
      animated: true,
    }, current));
    setDirty(true);
  }, [setEdges]);

  function addNode(spec) {
    const index = nodes.length;
    const rightmost = nodes.reduce((x, node) => Math.max(x, node.position.x), 0);
    const rowY = nodes[0]?.position.y ?? 200;
    const newNode = {
      id: createId(spec.type),
      type: "workflowNode",
      position: { x: rightmost + 360, y: rowY + Math.floor((index - 1) / 4) * 160 },
      data: {
        nodeType: spec.type,
        name: spec.label,
        params: defaultParams(spec),
        retry: { max_attempts: 1, backoff_seconds: 2, backoff_multiplier: 2 },
        timeoutSeconds: 30,
        onError: "stop",
        pinnedData: null,
        category: spec.category,
        spec,
      },
    };
    setNodes((current) => [...current, newNode]);
    setSelectedId(newNode.id);
    setDirty(true);
    setLibraryOpen(false);
  }

  function updateSelected(patch) {
    if (!selectedId) return;
    setNodes((current) => current.map((node) => (
      node.id === selectedId ? { ...node, data: { ...node.data, ...patch, validationError: "" } } : node
    )));
    setDirty(true);
  }

  function deleteSelected() {
    if (!selectedId) return;
    setNodes((current) => current.filter((node) => node.id !== selectedId));
    setEdges((current) => current.filter((edge) => edge.source !== selectedId && edge.target !== selectedId));
    setSelectedId(null);
    setJsonValidity({});
    setDirty(true);
  }

  const setFieldValidity = useCallback((name, invalid) => {
    setJsonValidity((current) => ({ ...current, [name]: invalid }));
  }, []);

  function applyValidationErrors(error) {
    const byNode = new Map();
    for (const issue of error?.issues ?? []) {
      if (issue.node_id && !byNode.has(issue.node_id)) {
        byNode.set(issue.node_id, issue.message ?? issue.msg ?? issue.code);
      }
    }
    setNodes((current) => current.map((node) => ({
      ...node,
      data: { ...node.data, validationError: byNode.get(node.id) ?? "" },
    })));
    const firstOffending = [...byNode.keys()][0];
    if (firstOffending) setSelectedId(firstOffending);
  }

  async function persistWorkflow() {
    if (invalidFields.length) throw new Error("Fix invalid JSON fields before saving.");
    if (record && !dirty) return record;
    const definition = toDefinition(name, description, nodes, edges);
    setSaving(true);
    try {
      const saved = record
        ? await apiRequest(`/workflows/${record.id}`, {
            method: "PUT",
            body: { ...definition, version: record.version },
          })
        : await apiRequest("/workflows", { method: "POST", body: definition });
      setRecord(saved);
      setName(saved.name);
      setDescription(saved.description ?? "");
      setNodes((current) => current.map((node) => ({ ...node, data: { ...node.data, validationError: "" } })));
      setDirty(false);
      setNotice({ kind: "success", text: "Workflow saved" });
      return saved;
    } catch (error) {
      applyValidationErrors(error);
      setNotice({ kind: "error", text: getErrorMessage(error) });
      throw error;
    } finally {
      setSaving(false);
    }
  }

  async function saveWorkflow() {
    try {
      const saved = await persistWorkflow();
      if (workflowId === "new") onWorkflowSaved(saved.id);
    } catch {
      // The validation or API message is already visible in the editor.
    }
  }

  async function testStep(nodeId, onDone) {
    if (invalidFields.length > 0) {
      setNotice({ kind: "error", text: "Fix invalid JSON fields before testing." });
      return;
    }
    setTestingStep(true);
    try {
      const definition = toDefinition(name, description, nodes, edges);
      const result = await apiRequest("/workflows/test-step", {
        method: "POST",
        body: {
          definition,
          node_id: nodeId,
          cached_outputs: canvasRun.outputs,
          use_pinned_data: true,
        },
      });
      setCanvasRun((current) => ({
        statuses: { ...current.statuses, ...result.node_statuses },
        inputs: { ...current.inputs, ...result.node_inputs },
        outputs: { ...current.outputs, ...result.node_outputs },
        errors: { ...current.errors, ...result.node_errors },
        durations: { ...current.durations, ...result.node_durations },
      }));
      if (result.node_errors?.[nodeId]) {
        setNotice({ kind: "error", text: result.node_errors[nodeId].message });
      } else {
        setNotice({ kind: "success", text: `Step tested (${result.node_durations?.[nodeId] ?? 0} ms)` });
      }
      if (onDone) onDone();
    } catch (error) {
      applyValidationErrors(error);
      setNotice({ kind: "error", text: getErrorMessage(error) });
    } finally {
      setTestingStep(false);
    }
  }

  async function runOnCanvas() {
    if (streamRef.current) {
      streamRef.current.close();
      streamRef.current = null;
    }
    setCanvasRunning(true);
    setCanvasRun({
      statuses: Object.fromEntries(nodes.map((n) => [n.id, "running"])),
      inputs: {},
      outputs: {},
      errors: {},
      durations: {},
    });
    try {
      const saved = await persistWorkflow();
      const queued = await apiRequest(`/workflows/${saved.id}/run`, { method: "POST" });
      const source = new EventSource(`/api/executions/${queued.execution_id}/stream`);
      streamRef.current = source;

      const applyExecutionSnapshot = (snapshot) => {
        const statuses = {};
        const inputs = {};
        const outputs = {};
        const errors = {};
        const durations = {};
        for (const run of snapshot.node_runs ?? []) {
          statuses[run.node_id] = run.status;
          if (run.input) inputs[run.node_id] = run.input;
          if (run.output) outputs[run.node_id] = run.output;
          if (run.error) errors[run.node_id] = run.error;
          if (run.duration_ms != null) durations[run.node_id] = run.duration_ms;
        }
        setCanvasRun({ statuses, inputs, outputs, errors, durations });
        if (["success", "failed", "cancelled"].includes(snapshot.status)) {
          source.close();
          streamRef.current = null;
          setCanvasRunning(false);
          setNotice({
            kind: snapshot.status === "success" ? "success" : "error",
            text: `Canvas run ${snapshot.status}`,
          });
        }
      };

      source.addEventListener("execution", (event) => {
        try {
          applyExecutionSnapshot(JSON.parse(event.data));
        } catch {
          // ignore malformed event chunk
        }
      });
      source.onerror = () => {
        source.close();
        streamRef.current = null;
        setCanvasRunning(false);
      };
    } catch (error) {
      applyValidationErrors(error);
      setCanvasRunning(false);
      if (error.message !== notice?.text) setNotice({ kind: "error", text: getErrorMessage(error) });
    }
  }

  async function runWorkflow() {
    setRunning(true);
    try {
      const saved = await persistWorkflow();
      const queued = await apiRequest(`/workflows/${saved.id}/run`, { method: "POST" });
      onOpenRun(queued.execution_id, saved.id);
    } catch (error) {
      applyValidationErrors(error);
      if (error.message !== notice?.text) setNotice({ kind: "error", text: getErrorMessage(error) });
    } finally {
      setRunning(false);
    }
  }

  function handleBack() {
    if (dirty && !window.confirm("You have unsaved changes. Leave without saving?")) return;
    onBack();
  }

  async function openHistory() {
    if (!record) return;
    setHistoryDialog(true);
    setHistoryLoading(true);
    try {
      const response = await apiRequest(`/workflows/${record.id}/executions?limit=25`);
      setHistoryItems(response.items ?? []);
    } catch (error) {
      setNotice({ kind: "error", text: getErrorMessage(error) });
    } finally {
      setHistoryLoading(false);
    }
  }

  function openCredentialDialog(defaultType = "smtp") {
    setCredentialForm((form) => ({ ...form, type: defaultType }));
    setCredentialDialog(true);
  }

  async function saveCredential(event) {
    event.preventDefault();
    setCredentialSaving(true);
    try {
      let data;
      if (credentialForm.type === "smtp") {
        data = {
          host: credentialForm.host,
          port: Number(credentialForm.port),
          username: credentialForm.username,
          password: credentialForm.password,
          from_address: credentialForm.from_address || undefined,
          starttls: credentialForm.starttls,
        };
      } else if (credentialForm.type === "http_bearer") {
        data = { token: credentialForm.token };
      } else if (credentialForm.type === "http_api_key") {
        data = { key: credentialForm.key, value: credentialForm.value, location: credentialForm.location };
      } else if (credentialForm.type === "http_basic") {
        data = { username: credentialForm.username, password: credentialForm.password };
      } else if (credentialForm.type === "postgres") {
        data = credentialForm.dsn.trim()
          ? { dsn: credentialForm.dsn.trim() }
          : {
              host: credentialForm.host,
              port: Number(credentialForm.port || 5432),
              database: credentialForm.database,
              user: credentialForm.username,
              password: credentialForm.password,
            };
      } else if (credentialForm.type === "llm") {
        data = {
          provider: credentialForm.provider,
          api_key: credentialForm.api_key,
          ...(credentialForm.base_url.trim() ? { base_url: credentialForm.base_url.trim() } : {}),
        };
      } else {
        data = { headers: JSON.parse(credentialForm.headersJson) };
      }
      const created = await apiRequest("/credentials", {
        method: "POST",
        body: { name: credentialForm.name, type: credentialForm.type, data },
      });
      setCredentials((items) => [...items, created].sort((a, b) => a.name.localeCompare(b.name)));
      if (selectedNode) {
        updateSelected({ params: { ...selectedNode.data.params, credential_id: created.id } });
      }
      setCredentialDialog(false);
      setCredentialForm({
        type: credentialForm.type,
        name: "",
        host: "",
        port: "587",
        username: "",
        password: "",
        from_address: "",
        starttls: true,
        token: "",
        key: "",
        value: "",
        location: "header",
        headersJson: "{\n  \"X-API-Key\": \"\"\n}",
        dsn: "",
        database: "",
        provider: "openai",
        api_key: "",
        base_url: "",
      });
      setNotice({ kind: "success", text: "Credential saved securely" });
    } catch (error) {
      setNotice({ kind: "error", text: getErrorMessage(error) });
    } finally {
      setCredentialSaving(false);
    }
  }

  async function createMcpServer(event) {
    event.preventDefault();
    setMcpSaving(true);
    let createdCredentialId = null;
    try {
      let credentialId = null;
      if (mcpForm.bearer_token) {
        const authCredential = await apiRequest("/credentials", { method: "POST", body: {
          name: `${mcpForm.name.trim()} auth`, type: "mcp_auth", data: { bearer_token: mcpForm.bearer_token },
        } });
        credentialId = authCredential.id;
        createdCredentialId = authCredential.id;
        setCredentials((items) => [...items, authCredential]);
      }
      const created = await apiRequest("/mcp-servers", { method: "POST", body: {
        name: mcpForm.name, url: mcpForm.url, transport: mcpForm.transport, credential_id: credentialId,
      } });
      setMcpServers((items) => [...items, created].sort((a, b) => a.name.localeCompare(b.name)));
      setMcpForm({ name: "", url: "", transport: "streamable_http", bearer_token: "" });
      setNotice({ kind: "success", text: `Connected to MCP server; cached ${created.tools_cache.length} tools` });
    } catch (error) {
      if (createdCredentialId) {
        try { await apiRequest(`/credentials/${createdCredentialId}`, { method: "DELETE" }); } catch { /* cleanup is best effort */ }
        setCredentials((items) => items.filter((credential) => credential.id !== createdCredentialId));
      }
      setNotice({ kind: "error", text: getErrorMessage(error) });
    } finally {
      setMcpSaving(false);
    }
  }

  async function refreshMcpServer(serverId) {
    try {
      const refreshed = await apiRequest(`/mcp-servers/${serverId}/refresh`, { method: "POST" });
      setMcpServers((items) => items.map((item) => item.id === serverId ? refreshed : item));
      setNotice({ kind: "success", text: `Refreshed ${refreshed.tools_cache.length} MCP tools` });
    } catch (error) {
      setNotice({ kind: "error", text: getErrorMessage(error) });
    }
  }

  async function deleteMcpServer(serverId) {
    try {
      await apiRequest(`/mcp-servers/${serverId}`, { method: "DELETE" });
      setMcpServers((items) => items.filter((item) => item.id !== serverId));
      setNotice({ kind: "success", text: "MCP server removed" });
    } catch (error) {
      setNotice({ kind: "error", text: getErrorMessage(error) });
    }
  }

  async function rotateWebhookToken() {
    if (!record) return;
    try {
      const updated = await apiRequest(`/workflows/${record.id}/webhook-token/rotate`, { method: "POST" });
      setRecord((current) => ({ ...current, webhook_url: updated.webhook_url, webhook_token: updated.webhook_token }));
      setNotice({ kind: "success", text: "Webhook token rotated" });
    } catch (error) {
      setNotice({ kind: "error", text: getErrorMessage(error) });
    }
  }

  async function toggleWorkflowActive() {
    if (!record) return;
    try {
      const updated = await apiRequest(`/workflows/${record.id}/active`, {
        method: "PATCH",
        body: { is_active: !record.is_active },
      });
      setRecord((current) => ({ ...current, is_active: updated.is_active }));
      const isScheduled = nodes.some((node) => node.data.nodeType === "schedule");
      const subject = isScheduled ? "Schedule" : "Webhook";
      setNotice({ kind: "success", text: updated.is_active ? `${subject} activated` : `${subject} paused` });
    } catch (error) {
      setNotice({ kind: "error", text: getErrorMessage(error) });
    }
  }

  function tidyLayout() {
    if (nodes.length === 0) return;
    const incoming = new Map(nodes.map((n) => [n.id, 0]));
    const adj = new Map(nodes.map((n) => [n.id, []]));
    for (const edge of edges) {
      if (adj.has(edge.source) && incoming.has(edge.target)) {
        adj.get(edge.source).push(edge.target);
        incoming.set(edge.target, (incoming.get(edge.target) ?? 0) + 1);
      }
    }
    const layer = new Map(nodes.map((n) => [n.id, 0]));
    const queue = nodes.filter((n) => (incoming.get(n.id) ?? 0) === 0).map((n) => n.id);
    const seen = new Set();
    while (queue.length > 0) {
      const cur = queue.shift();
      if (seen.has(cur)) continue;
      seen.add(cur);
      const curLayer = layer.get(cur) ?? 0;
      for (const nxt of adj.get(cur) ?? []) {
        layer.set(nxt, Math.max(layer.get(nxt) ?? 0, curLayer + 1));
        incoming.set(nxt, (incoming.get(nxt) ?? 1) - 1);
        if ((incoming.get(nxt) ?? 0) <= 0) queue.push(nxt);
      }
    }
    const byLayer = new Map();
    for (const node of nodes) {
      const col = layer.get(node.id) ?? 0;
      if (!byLayer.has(col)) byLayer.set(col, []);
      byLayer.get(col).push(node.id);
    }
    const coords = new Map();
    for (const [col, ids] of byLayer.entries()) {
      ids.forEach((id, row) => {
        coords.set(id, { x: 80 + col * 300, y: 80 + row * 165 });
      });
    }
    setNodes((current) => current.map((n) => ({ ...n, position: coords.get(n.id) ?? n.position })));
    setDirty(true);
    setNotice({ kind: "success", text: "Canvas layout tidied" });
  }

  function exportWorkflowJson() {
    const definition = toDefinition(name, description, nodes, edges);
    const blob = new Blob([JSON.stringify(definition, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `${(definition.name || "workflow").toLowerCase().replaceAll(/[^a-z0-9_-]+/g, "-")}.flowbridge.json`;
    link.click();
    URL.revokeObjectURL(url);
    setNotice({ kind: "success", text: "Exported workflow JSON" });
  }

  useEffect(() => {
    const onKeyDown = (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        if (!loading && !saving && invalidFields.length === 0) {
          saveWorkflow();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  });

  if (loading) {
    return <div className="center-state"><LoaderCircle className="spin" size={22} /> Loading workflow…</div>;
  }

  return (
    <div className="editor-page">
      <header className="editor-topbar">
        <div className="editor-brand">
          <button className="icon-button back-button" onClick={handleBack} aria-label="Back to workflows"><ArrowLeft size={18} /></button>
          <span className="brand-mark small">F</span>
          <span className="brand-word">flow<span>bridge</span></span>
          <span className="crumb-separator">/</span>
          <span className="crumb-current">Editor</span>
        </div>
        <div className="editor-title">
          <input aria-label="Workflow name" value={name} onChange={(event) => { setName(event.target.value); setDirty(true); }} />
          <input className="editor-description" aria-label="Workflow description" placeholder="Add a short description…" value={description} onChange={(event) => { setDescription(event.target.value); setDirty(true); }} />
        </div>
        <div className="editor-save-state">
          <span className={`save-indicator ${dirty ? "unsaved" : ""}`}>
            <span /> {dirty ? "Unsaved changes" : record ? `Saved · v${record.version}` : "New workflow"}
          </span>
        </div>
        <div className="editor-actions">
          {record?.id && (
            <button className="button secondary compact" onClick={openHistory} title="Execution history"><Clock3 size={15} /><span>History</span></button>
          )}
          <button className="button secondary compact" onClick={exportWorkflowJson} title="Export workflow JSON"><Download size={15} /><span>Export</span></button>
          <button className="button secondary compact" onClick={() => setMcpDialog(true)} title="Manage MCP servers"><PlugZap size={15} /><span>MCP</span></button>
          <button className="button secondary compact" onClick={saveWorkflow} disabled={saving || invalidFields.length > 0} title="Save workflow (Ctrl/Cmd + S)">
            {saving ? <LoaderCircle className="spin" size={15} /> : <Save size={15} />}
            <span>{saving ? "Saving" : "Save"}</span>
          </button>
          <button className="button secondary compact" onClick={runOnCanvas} disabled={canvasRunning || running || saving || invalidFields.length > 0}>
            {canvasRunning ? <LoaderCircle className="spin" size={15} /> : <Play size={14} />}
            <span>{canvasRunning ? "Running…" : "Test"}</span>
          </button>
          <button className="button primary compact run-button" onClick={runWorkflow} disabled={running || saving || invalidFields.length > 0}>
            {running ? <LoaderCircle className="spin" size={15} /> : <Play size={14} fill="currentColor" />}
            <span>{running ? "Queueing…" : "Run"}</span>
          </button>
        </div>
      </header>

      <div className={`editor-workspace ${selectedNode ? "with-inspector" : ""}`}>
        <aside className="node-library">
          <div className="library-heading">
            <div><span className="panel-kicker">BUILD</span><h2>Node library</h2></div>
            <button className="icon-button mobile-library-close" aria-label="Close node library" onClick={() => setLibraryOpen(false)}><X size={16} /></button>
          </div>
          <label className="library-search">
            <Search size={14} />
            <input
              type="search"
              placeholder="Search nodes…"
              value={nodeSearch}
              onChange={(event) => setNodeSearch(event.target.value)}
            />
          </label>
          {filteredGroups.length === 0 && (
            <p className="library-copy">No nodes match “{nodeSearch}”.</p>
          )}
          {filteredGroups.map((group) => (
            <section className="library-group" key={group.category}>
              <h3>{group.category}</h3>
              {group.entries.map((spec) => {
                const Icon = nodeIcons[spec.type] ?? CircleHelp;
                return (
                  <button className="library-node" key={spec.type} onClick={() => addNode(spec)}>
                    <span className={`library-node-icon ${group.category}`}><Icon size={16} /></span>
                    <span className="library-node-label">{spec.label}<small>{spec.description}</small></span>
                    <Plus className="library-add" size={14} />
                  </button>
                );
              })}
            </section>
          ))}
          <div className="library-tip"><CircleHelp size={15} /><span>Connect the trigger to every step. Branches can use true / false handles.</span></div>
        </aside>

        <main className="canvas-area">
          <div className="canvas-toolbar">
            <button className="canvas-tool active"><span className="canvas-tool-dot" /> Workflow</button>
            <div className="canvas-toolbar-right">
              {record?.webhook_url && nodes.some((node) => node.data.nodeType === "webhook") && <div className={`webhook-chip ${record.is_active ? "" : "is-paused"}`}>
                <button
                  type="button"
                  className={`webhook-state ${record.is_active ? "active" : "paused"}`}
                  onClick={toggleWorkflowActive}
                  title={record.is_active ? "Pause webhook" : "Activate webhook"}
                >
                  {record.is_active ? "Active" : "Paused"}
                </button>
                <code>{window.location.origin}{record.webhook_url}</code>
                <button type="button" onClick={async () => { await navigator.clipboard.writeText(`${window.location.origin}${record.webhook_url}`); setNotice({ kind: "success", text: "Webhook URL copied" }); }}>Copy URL</button>
                <button type="button" onClick={rotateWebhookToken}>Rotate</button>
              </div>}
              {record?.id && nodes.find((node) => node.data.nodeType === "schedule") && (() => {
                const scheduleNode = nodes.find((node) => node.data.nodeType === "schedule");
                const cron = scheduleNode?.data?.params?.cron || "*/5 * * * *";
                const tz = scheduleNode?.data?.params?.timezone || "UTC";
                return (
                  <div className={`webhook-chip ${record.is_active ? "" : "is-paused"}`}>
                    <button
                      type="button"
                      className={`webhook-state ${record.is_active ? "active" : "paused"}`}
                      onClick={toggleWorkflowActive}
                      title={record.is_active ? "Pause schedule" : "Activate schedule"}
                    >
                      {record.is_active ? "Active" : "Paused"}
                    </button>
                    <code>{cron} · {tz}</code>
                  </div>
                );
              })()}
              <span className="canvas-count">{nodes.length} nodes <span>·</span> {edges.length} connections</span>
              <button type="button" className="button secondary compact" onClick={tidyLayout} title="Auto-arrange nodes left to right"><LayoutGrid size={14} /><span>Tidy</span></button>
              <button className="button secondary compact add-node-mobile" onClick={() => setLibraryOpen(true)}><Plus size={15} /> Add node</button>
            </div>
          </div>
          <div className="canvas-inner">
            <ReactFlow
              className="light"
              nodes={displayNodes}
              edges={displayEdges}
              nodeTypes={nodeTypes}
              onNodesChange={markNodeChanges}
              onEdgesChange={markEdgeChanges}
              onConnect={onConnect}
              onNodeClick={(_event, node) => setSelectedId(node.id)}
              onPaneClick={() => setSelectedId(null)}
              deleteKeyCode={["Backspace", "Delete"]}
              fitView
              fitViewOptions={{ padding: 0.15, maxZoom: 1.15 }}
              minZoom={0.25}
              maxZoom={1.5}
              defaultEdgeOptions={{ type: "smoothstep", animated: true }}
            >
              <FitViewOnNodeCount count={nodes.length} />
              <Background variant={BackgroundVariant.Dots} gap={22} size={1} color="#cbd5e1" />
              <Controls position="bottom-left" showInteractive={false} />
              <MiniMap
                position="top-right"
                pannable
                zoomable
                nodeColor={(node) => node.data?.category === "trigger" ? "#8b5cf6" : node.data?.category === "logic" ? "#10b981" : "#3b82f6"}
              />
            </ReactFlow>
            {nodes.length === 1 && edges.length === 0 && (
              <div className="canvas-hint"><span className="hint-line" /> Add a node and connect it to start building</div>
            )}
          </div>
        </main>

        {selectedNode && (
          <NodeInspector
            node={selectedNode}
            onUpdate={(patch) => patch === null ? setSelectedId(null) : updateSelected(patch)}
            onDelete={deleteSelected}
            invalidFields={invalidFields}
            onValidityChange={setFieldValidity}
            credentials={credentials}
            onManageCredentials={openCredentialDialog}
            mcpServers={mcpServers}
            onManageMcpServers={() => setMcpDialog(true)}
            workflowsList={workflowsList}
            currentWorkflowId={record?.id ?? null}
            onCopyExpression={async (expr) => {
              await navigator.clipboard.writeText(expr);
              setNotice({ kind: "success", text: `Copied ${expr}` });
            }}
            onTestStep={testStep}
            testingStep={testingStep}
            nodeInput={canvasRun.inputs[selectedNode.id] ?? (() => {
              const incomingEdge = edges.find((e) => e.target === selectedNode.id);
              return incomingEdge ? canvasRun.outputs[incomingEdge.source]?.[incomingEdge.sourceHandle ?? "main"] ?? null : null;
            })()}
            nodeOutput={canvasRun.outputs[selectedNode.id] ?? null}
            nodeError={canvasRun.errors[selectedNode.id] ?? null}
            nodeDuration={canvasRun.durations[selectedNode.id] ?? null}
          />
        )}
      </div>
      {libraryOpen && (
        <div className="library-mobile-backdrop" onClick={() => setLibraryOpen(false)}>
          <div className="library-mobile-sheet" role="dialog" aria-modal="true" aria-label="Add a workflow node" onClick={(event) => event.stopPropagation()}>
            <div className="library-heading">
              <div><span className="panel-kicker">BUILD</span><h2>Add a step</h2></div>
              <button className="icon-button" aria-label="Close node picker" onClick={() => setLibraryOpen(false)}><X size={16} /></button>
            </div>
            <p className="library-copy">Choose a node to add it to the canvas.</p>
            {filteredGroups.map((group) => (
              <section className="library-group" key={group.category}>
                <h3>{group.category}</h3>
                {group.entries.map((spec) => {
                  const Icon = nodeIcons[spec.type] ?? CircleHelp;
                  return (
                    <button className="library-node" key={spec.type} onClick={() => addNode(spec)}>
                      <span className={`library-node-icon ${group.category}`}><Icon size={16} /></span>
                      <span className="library-node-label">{spec.label}<small>{spec.description}</small></span>
                      <Plus className="library-add" size={14} />
                    </button>
                  );
                })}
              </section>
            ))}
          </div>
        </div>
      )}
      {credentialDialog && <div className="dialog-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setCredentialDialog(false); }}>
        <form className="dialog-card" onSubmit={saveCredential}>
          <div className="dialog-heading"><div><span className="panel-kicker">CREDENTIALS</span><h2>Add credential</h2></div><button type="button" className="icon-button" onClick={() => setCredentialDialog(false)} aria-label="Close"><X size={17} /></button></div>
          <label className="field">
            <span>Credential type</span>
            <select value={credentialForm.type} onChange={(event) => setCredentialForm((form) => ({ ...form, type: event.target.value }))}>
              <option value="smtp">SMTP (Email)</option>
              <option value="http_bearer">HTTP Bearer Token</option>
              <option value="http_api_key">HTTP API Key</option>
              <option value="http_basic">HTTP Basic Auth</option>
              <option value="http_header">HTTP Custom Headers</option>
              <option value="postgres">PostgreSQL Database</option>
              <option value="llm">LLM Provider (OpenAI / Anthropic)</option>
            </select>
          </label>
          <label className="field"><span>Credential name</span><input required type="text" value={credentialForm.name} onChange={(event) => setCredentialForm((form) => ({ ...form, name: event.target.value }))} /></label>
          {credentialForm.type === "smtp" && <>
            {[["host", "SMTP host"], ["port", "Port"], ["username", "Username"], ["password", "Password"], ["from_address", "Default from address"]].map(([key, label]) => <label className="field" key={key}><span>{label}</span><input required={key !== "from_address"} type={key === "password" ? "password" : key === "port" ? "number" : "text"} value={credentialForm[key]} onChange={(event) => setCredentialForm((form) => ({ ...form, [key]: event.target.value }))} /></label>)}
            <label className="toggle-field"><span>Use STARTTLS</span><input type="checkbox" checked={credentialForm.starttls} onChange={(event) => setCredentialForm((form) => ({ ...form, starttls: event.target.checked }))} /></label>
          </>}
          {credentialForm.type === "http_bearer" && (
            <label className="field"><span>Bearer token</span><input required type="password" value={credentialForm.token} onChange={(event) => setCredentialForm((form) => ({ ...form, token: event.target.value }))} /></label>
          )}
          {credentialForm.type === "http_api_key" && <>
            <label className="field"><span>Key name</span><input required type="text" placeholder="X-API-Key" value={credentialForm.key} onChange={(event) => setCredentialForm((form) => ({ ...form, key: event.target.value }))} /></label>
            <label className="field"><span>Value</span><input required type="password" value={credentialForm.value} onChange={(event) => setCredentialForm((form) => ({ ...form, value: event.target.value }))} /></label>
            <label className="field"><span>Send in</span><select value={credentialForm.location} onChange={(event) => setCredentialForm((form) => ({ ...form, location: event.target.value }))}><option value="header">Header</option><option value="query">Query string</option></select></label>
          </>}
          {credentialForm.type === "http_basic" && <>
            <label className="field"><span>Username</span><input required type="text" value={credentialForm.username} onChange={(event) => setCredentialForm((form) => ({ ...form, username: event.target.value }))} /></label>
            <label className="field"><span>Password</span><input required type="password" value={credentialForm.password} onChange={(event) => setCredentialForm((form) => ({ ...form, password: event.target.value }))} /></label>
          </>}
          {credentialForm.type === "http_header" && (
            <label className="field"><span>Headers (JSON object)</span><textarea className="code-input" rows={4} spellCheck="false" value={credentialForm.headersJson} onChange={(event) => setCredentialForm((form) => ({ ...form, headersJson: event.target.value }))} /></label>
          )}
          {credentialForm.type === "postgres" && <>
            <label className="field"><span>Connection DSN (optional if host/db set)</span><input type="password" placeholder="postgresql://user:pass@host:5432/db" value={credentialForm.dsn} onChange={(event) => setCredentialForm((form) => ({ ...form, dsn: event.target.value }))} /></label>
            {!credentialForm.dsn.trim() && <>
              <label className="field"><span>Host</span><input required type="text" value={credentialForm.host} onChange={(event) => setCredentialForm((form) => ({ ...form, host: event.target.value }))} /></label>
              <label className="field"><span>Port</span><input type="number" value={credentialForm.port} onChange={(event) => setCredentialForm((form) => ({ ...form, port: event.target.value }))} /></label>
              <label className="field"><span>Database</span><input required type="text" value={credentialForm.database} onChange={(event) => setCredentialForm((form) => ({ ...form, database: event.target.value }))} /></label>
              <label className="field"><span>Username</span><input required type="text" value={credentialForm.username} onChange={(event) => setCredentialForm((form) => ({ ...form, username: event.target.value }))} /></label>
              <label className="field"><span>Password</span><input type="password" value={credentialForm.password} onChange={(event) => setCredentialForm((form) => ({ ...form, password: event.target.value }))} /></label>
            </>}
          </>}
          {credentialForm.type === "llm" && <>
            <label className="field"><span>Provider</span><select value={credentialForm.provider} onChange={(event) => setCredentialForm((form) => ({ ...form, provider: event.target.value }))}><option value="openai">OpenAI</option><option value="anthropic">Anthropic</option><option value="openai_compatible">OpenAI-compatible</option></select></label>
            <label className="field"><span>API Key</span><input required type="password" value={credentialForm.api_key} onChange={(event) => setCredentialForm((form) => ({ ...form, api_key: event.target.value }))} /></label>
            <label className="field"><span>Base URL (optional)</span><input type="text" placeholder="https://api.openai.com/v1" value={credentialForm.base_url} onChange={(event) => setCredentialForm((form) => ({ ...form, base_url: event.target.value }))} /></label>
          </>}
          <p className="muted-copy">Secrets are encrypted before they are stored and are never shown again.</p>
          <div className="dialog-actions"><button className="button secondary" type="button" onClick={() => setCredentialDialog(false)}>Cancel</button><button className="button primary" type="submit" disabled={credentialSaving}>{credentialSaving ? "Saving…" : "Save credential"}</button></div>
        </form>
      </div>}
      {mcpDialog && <div className="dialog-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setMcpDialog(false); }}>
        <div className="dialog-card mcp-dialog" role="dialog" aria-modal="true" aria-label="Manage MCP servers">
          <div className="dialog-heading"><div><span className="panel-kicker">INTEGRATIONS</span><h2>MCP servers</h2></div><button type="button" className="icon-button" onClick={() => setMcpDialog(false)} aria-label="Close"><X size={17} /></button></div>
          <form onSubmit={createMcpServer}>
            {[ ["name", "Server name"], ["url", "Server URL"], ["bearer_token", "Bearer token (optional)"] ].map(([key, label]) => <label className="field" key={key}><span>{label}</span><input required={key !== "bearer_token"} type={key === "bearer_token" ? "password" : "text"} placeholder={key === "url" ? "https://mcp.example.com/mcp" : ""} value={mcpForm[key]} onChange={(event) => setMcpForm((form) => ({ ...form, [key]: event.target.value }))} /></label>)}
            <label className="field"><span>Transport</span><select value={mcpForm.transport} onChange={(event) => setMcpForm((form) => ({ ...form, transport: event.target.value }))}><option value="streamable_http">Streamable HTTP</option><option value="sse">Server-Sent Events (SSE)</option></select></label>
            <div className="dialog-actions"><button className="button primary" type="submit" disabled={mcpSaving}>{mcpSaving ? "Connecting…" : "Connect and fetch tools"}</button></div>
          </form>
          <div className="divider-label"><span>Connected servers</span></div>
          <div className="mcp-server-list">{mcpServers.length === 0 ? <p className="muted-copy">No MCP servers connected yet.</p> : mcpServers.map((server) => <div className="mcp-server-row" key={server.id}><div><strong>{server.name}</strong><small>{server.transport} · {server.tools_cache.length} tools</small><div className="mcp-tool-names">{server.tools_cache.map((tool) => tool.name).join(", ")}</div></div><button className="button secondary compact" type="button" onClick={() => refreshMcpServer(server.id)}>Refresh</button><button className="danger-quiet" type="button" onClick={() => deleteMcpServer(server.id)}>Delete</button></div>)}</div>
        </div>
      </div>}
      {historyDialog && <div className="dialog-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setHistoryDialog(false); }}>
        <div className="dialog-card mcp-dialog" role="dialog" aria-modal="true" aria-label="Workflow execution history">
          <div className="dialog-heading"><div><span className="panel-kicker">EXECUTIONS</span><h2>Run history</h2></div><button type="button" className="icon-button" onClick={() => setHistoryDialog(false)} aria-label="Close"><X size={17} /></button></div>
          {historyLoading ? (
            <p className="muted-copy"><LoaderCircle className="spin" size={15} /> Loading runs…</p>
          ) : historyItems.length === 0 ? (
            <p className="muted-copy">No executions recorded for this workflow yet.</p>
          ) : (
            <div className="history-list">
              {historyItems.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className="history-row"
                  onClick={() => { setHistoryDialog(false); onOpenRun(item.id, record.id); }}
                >
                  <span className={`run-status ${item.status}`}>{item.status}</span>
                  <span className="history-meta">
                    <strong>{item.trigger_type} trigger</strong>
                    <small>{new Date(item.queued_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}</small>
                  </span>
                  <span className="history-id">{item.id.slice(0, 8)}</span>
                </button>
              ))}
            </div>
          )}
        </div>
      </div>}
      {notice && <div className={`toast ${notice.kind}`} role="status">{notice.kind === "success" ? <Check size={16} /> : <CircleHelp size={16} />}{notice.text}</div>}
    </div>
  );
}
