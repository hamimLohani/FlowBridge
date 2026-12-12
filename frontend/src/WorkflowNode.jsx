import { memo } from "react";
import { Handle, Position } from "@xyflow/react";
import {
  Bot,
  Braces,
  CheckCircle2,
  Clock3,
  Code2,
  Database,
  GitBranch,
  GitFork,
  GitMerge,
  Globe2,
  Hourglass,
  ListTree,
  LoaderCircle,
  Mail,
  Pin,
  Play,
  PlugZap,
  Radio,
  Reply,
  SkipForward,
  Workflow,
  XCircle,
} from "lucide-react";

const icons = {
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

function WorkflowNode({ data, selected }) {
  const Icon = icons[data.nodeType] ?? Braces;
  const summary =
    data.nodeType === "http_request"
      ? `${data.params?.method ?? "GET"} · ${data.params?.url || "Add a URL"}`
      : data.nodeType === "schedule"
        ? `${data.params?.cron || "*/5 * * * *"} · ${data.params?.timezone || "UTC"}`
        : data.nodeType === "webhook"
          ? `${data.params?.http_method ?? "POST"} · ${data.params?.response_mode ?? "on_received"}`
          : data.nodeType === "respond_to_webhook"
            ? `HTTP ${data.params?.status_code ?? 200}`
            : data.nodeType === "switch"
              ? `${(data.params?.rules ?? []).length} rules + default`
              : data.nodeType === "merge"
                ? `${data.params?.mode ?? "append"} items`
                : data.nodeType === "split_out"
                  ? `Split ${data.params?.field || "items"}`
                  : data.nodeType === "wait"
                    ? `Pause ${data.params?.seconds ?? 1}s`
                    : data.nodeType === "code"
                      ? `Python · ${data.params?.mode === "run_once_for_each_item" ? "per item" : "all items"}`
                      : data.nodeType === "sql_query"
                        ? (data.params?.query || "SQL query")
                        : data.nodeType === "ai_agent"
                          ? `${data.params?.model || "gpt-4o-mini"} · ${(data.params?.server_ids ?? []).length} MCP`
                          : data.nodeType === "execute_workflow"
                            ? (data.params?.workflow_id ? `Sub-workflow ${String(data.params.workflow_id).slice(0, 8)}` : "Pick workflow")
                            : data.nodeType === "data_processing"
                              ? `${data.params?.operation ?? "set"} fields`
                              : data.nodeType === "condition"
                                ? `${data.params?.operator ?? "equals"} condition`
                                : data.spec?.description ?? "Configure this node";
  const outputs = data.spec?.outputs ?? ["main"];
  const runStatus = data.runStatus;
  const isPinned = Array.isArray(data.pinnedData);

  return (
    <article className={`flow-node ${data.category ?? "action"} ${selected ? "selected" : ""} ${data.validationError ? "has-error" : ""} ${runStatus ? `status-${runStatus}` : ""}`}>
      {data.category !== "trigger" && (
        <Handle className="flow-handle target-handle" type="target" position={Position.Left} id="main" />
      )}
      <div className="flow-node-top">
        <span className="flow-node-icon"><Icon size={15} strokeWidth={2.2} /></span>
        <span className="flow-node-type">{data.spec?.label ?? data.nodeType}</span>
        {isPinned && <span className="pinned-pill" title="Pinned test data"><Pin size={10} /> PINNED</span>}
        {runStatus && (
          <span className={`node-run-badge ${runStatus}`} title={`Status: ${runStatus}`}>
            {runStatus === "success" && <CheckCircle2 size={13} />}
            {runStatus === "failed" && <XCircle size={13} />}
            {runStatus === "running" && <LoaderCircle className="spin" size={13} />}
            {runStatus === "skipped" && <SkipForward size={13} />}
          </span>
        )}
        {!runStatus && !isPinned && data.category === "trigger" && <span className="trigger-pill">START</span>}
      </div>
      <div className="flow-node-name">{data.name || "Untitled node"}</div>
      <div className="flow-node-summary" title={data.validationError || summary}>{data.validationError || summary}</div>
      <div className="flow-node-footer">
        <span>
          {data.runDurationMs != null
            ? `${data.runDurationMs} ms`
            : outputs.length > 1 ? `${outputs.length} branches` : "1 output"}
        </span>
        {outputs.length > 1 && <span className="branch-labels">{outputs.join(" · ")}</span>}
      </div>
      {outputs.map((output, index) => (
        <Handle
          key={output}
          className={`flow-handle source-handle ${output !== "main" ? `handle-${output}` : ""}`}
          type="source"
          position={Position.Right}
          id={output}
          style={
            outputs.length > 2
              ? { top: `${24 + index * (64 / (outputs.length - 1))}%` }
              : outputs.length > 1
                ? { top: `${62 + index * 22}%` }
                : undefined
          }
        />
      ))}
    </article>
  );
}

export default memo(WorkflowNode);
