"use client";

import { Paperclip, Plus } from "lucide-react";
import { FormEvent, useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "../lib/navigation";
import { ago, api, readError, uploadWorkspaceFile } from "../api/client";
import { CollabEditor, type CollabHandle } from "./CollabEditor";

type FileContent = {
  text?: string;
  checked?: boolean;
  view?: string;
  rows?: unknown[];
  source?: string;
  file_id?: string;
  filename?: string;
  byte_size?: number;
  kind?: string;
  status?: string;
  progress?: number;
  chunk_count?: number;
  pdf_page?: number | null;
  error?: string | null;
  vector_ready?: boolean;
};

type Block = {
  id: string;
  type: string;
  content: FileContent;
  position: number;
};

type Page = {
  id: string;
  title: string;
  icon: string;
  version: number;
  properties: { status?: string; tags?: string[] };
  owner_name: string | null;
  index_status: string;
  vector_ready: boolean;
  index_error: string | null;
  chunk_count: number;
  indexed_at: string | null;
  blocks: Block[];
  role: string;
};

type Task = { id: string; title: string; status: string; priority: string; area: string };
type Citation = { source_id?: number; page_id: string; title: string; snippet: string; pdf_page?: number };
type Proposal = { block_id: string; before: string; after: string; reason: string };
type Done = {
  model?: string;
  route?: string;
  latency_ms?: number;
  ttft_ms?: number;
  tokens?: number;
  cache_hit?: boolean;
  grounded?: boolean;
  citations?: Citation[];
  proposals?: Proposal[];
};
type Attachment = { id: string; pageId: string; filename: string; status: string; chunkCount: number; error?: string | null };

const STATUSES = ["Todo", "In Progress", "In Review", "Completed"];

const COMMANDS = [
  { command: "/file", label: "File", accept: ".pdf,.docx,.pptx,.md,.markdown" },
  { command: "/pdf", label: "PDF", accept: ".pdf,.docx,.pptx,.md,.markdown" },
];

export function Editor() {
  const { workspaceId = "", pageId = "" } = useParams();
  const navigate = useNavigate();
  const [page, setPage] = useState<Page | null>(null);
  const [blocks, setBlocks] = useState<Block[]>([]);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [error, setError] = useState("");
  const [prompt, setPrompt] = useState("");
  const [answer, setAnswer] = useState("");
  const [meta, setMeta] = useState<Done | null>(null);
  const [proposals, setProposals] = useState<Proposal[]>([]);
  const [askMode, setAskMode] = useState<"answer" | "edit">("answer");
  const [asking, setAsking] = useState(false);
  const [live, setLive] = useState(false);
  const [liveIndex, setLiveIndex] = useState("");
  const [command, setCommand] = useState("");
  const [dragging, setDragging] = useState(false);
  const [pending, setPending] = useState<{ name: string; pct: number } | null>(null);
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const pagePicker = useRef<HTMLInputElement>(null);
  const contextPicker = useRef<HTMLInputElement>(null);
  const collabRef = useRef<CollabHandle>(null);

  async function load() {
    const [pageResponse, taskResponse] = await Promise.all([
      api(`/workspaces/${workspaceId}/pages/${pageId}`),
      api(`/workspaces/${workspaceId}/tasks`),
    ]);
    if (!pageResponse.ok) {
      setError(await readError(pageResponse));
      return;
    }
    const body = (await pageResponse.json()) as Page;
    setPage(body);
    setBlocks(body.blocks);
    setLiveIndex("");
    if (taskResponse.ok) {
      const taskBody = (await taskResponse.json()) as { tasks: Task[] };
      setTasks(taskBody.tasks);
    }
  }

  useEffect(() => {
    void load();
  }, [workspaceId, pageId]);

  async function rename(title: string) {
    const response = await api(`/workspaces/${workspaceId}/pages/${pageId}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    });
    if (!response.ok) {
      setError(await readError(response));
      return;
    }
    setPage((await response.json()) as Page);
  }

  async function cycle(task: Task) {
    const status = STATUSES[(STATUSES.indexOf(task.status) + 1) % STATUSES.length];
    const response = await api(`/workspaces/${workspaceId}/tasks/${task.id}`, {
      method: "PATCH",
      body: JSON.stringify({ status }),
    });
    if (!response.ok) {
      setError(await readError(response));
      return;
    }
    const body = (await response.json()) as { tasks: Task[] };
    setTasks(body.tasks);
  }

  function applyPage(body: Page) {
    setPage(body);
    setBlocks(body.blocks);
  }

  async function sendFiles(list: FileList | File[], mode: "attach" | "context") {
    for (const file of Array.from(list)) {
      setPending({ name: file.name, pct: 0 });
      let response: Response;
      try {
        response = await uploadWorkspaceFile(workspaceId, file, mode, pageId, (pct) => setPending({ name: file.name, pct }));
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : "Không gửi được file.");
        setPending(null);
        return;
      }
      if (!response.ok) {
        setError(await readError(response));
        setPending(null);
        return;
      }
      const body = (await response.json()) as {
        file: { id: string; block_id?: string; page_id: string; filename: string; status: string; chunk_count: number; byte_size?: number; kind?: string; error?: string | null };
        page: Page;
      };
      if (mode === "attach") {
        applyPage(body.page);
        collabRef.current?.insertFile({
          blockId: body.file.block_id || crypto.randomUUID(),
          id: body.file.id,
          filename: body.file.filename,
          kind: body.file.kind,
          status: body.file.status,
          byteSize: body.file.byte_size,
          chunkCount: body.file.chunk_count,
        });
      } else {
        setAttachments((current) => [
          ...current,
          { id: body.file.id, pageId: body.file.page_id, filename: body.file.filename, status: body.file.status, chunkCount: body.file.chunk_count, error: body.file.error },
        ]);
      }
      setPending(null);
    }
  }

  useEffect(() => {
    const watched = [
      ...blocks.filter((block) => block.type === "file" && block.content.file_id && block.content.status !== "failed" && !(block.content.chunk_count && block.content.status === "indexed")).map((block) => block.content.file_id as string),
      ...attachments.filter((item) => item.status !== "indexed" && item.status !== "failed").map((item) => item.id),
    ];
    if (!watched.length) return;
    const timer = window.setInterval(() => {
      void (async () => {
        for (const id of watched) {
          const response = await api(`/workspaces/${workspaceId}/files/${id}`);
          if (!response.ok) continue;
          const file = (await response.json()) as { id: string; status: string; chunk_count: number; progress: number; error?: string | null; filename: string };
          collabRef.current?.updateFile(file.id, {
            status: file.status,
            chunkCount: file.chunk_count,
            progress: file.progress,
            error: file.error || "",
            filename: file.filename,
          });
          setBlocks((current) =>
            current.map((block) =>
              block.content.file_id === file.id && !block.content.pdf_page
                ? { ...block, content: { ...block.content, status: file.status, chunk_count: file.chunk_count, progress: file.progress, error: file.error, filename: file.filename } }
                : block,
            ),
          );
          setAttachments((current) =>
            current.map((item) => (item.id === file.id ? { ...item, status: file.status, chunkCount: file.chunk_count, error: file.error } : item)),
          );
        }
      })();
    }, 2000);
    return () => window.clearInterval(timer);
  }, [attachments, blocks, workspaceId]);

  useEffect(() => {
    const match = window.location.hash.match(/^#pdf-(\d+)$/);
    if (!match) return;
    document.querySelector(`[data-pdf-page="${match[1]}"]`)?.scrollIntoView({ block: "center" });
  }, [blocks]);

  function openCitation(citation: Citation) {
    if (citation.page_id === pageId && citation.pdf_page) {
      document.querySelector(`[data-pdf-page="${citation.pdf_page}"]`)?.scrollIntoView({ block: "center" });
      return;
    }
    navigate(`/w/${workspaceId}/p/${citation.page_id}${citation.pdf_page ? `#pdf-${citation.pdf_page}` : ""}`);
  }

  async function ask(event: FormEvent, mode: "answer" | "edit" = "answer") {
    event.preventDefault();
    if (prompt.trim().length < 2) return;
    setAskMode(mode);
    setAsking(true);
    setAnswer("");
    setMeta(null);
    setProposals([]);
    setError("");
    const response = await api(`/workspaces/${workspaceId}/ai/stream`, {
      method: "POST",
      body: JSON.stringify({
        prompt,
        page_id: pageId,
        scope: "page",
        attachment_page_ids: attachments.map((item) => item.pageId),
        mode,
      }),
    });
    if (!response.ok || !response.body) {
      setError(await readError(response));
      setAsking(false);
      return;
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const step = await reader.read();
      if (step.done) break;
      buffer += decoder.decode(step.value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";
      for (const part of parts) {
        const name = part.match(/^event: (.+)$/m)?.[1];
        const dataLine = part.match(/^data: (.+)$/m)?.[1];
        if (!name || !dataLine) continue;
        const data = JSON.parse(dataLine) as Done & { text?: string; detail?: string };
        if (name === "token" && data.text) setAnswer((current) => current + data.text);
        if (name === "done") {
          setMeta(data);
          setProposals(data.proposals || []);
        }
        if (name === "error" && data.detail) setError(data.detail);
      }
    }
    setAsking(false);
  }

  function acceptProposal(item: Proposal) {
    collabRef.current?.replaceText(item.block_id, item.after);
    setProposals((current) => current.filter((proposal) => proposal.block_id !== item.block_id));
  }

  function rejectProposal(item: Proposal) {
    setProposals((current) => current.filter((proposal) => proposal.block_id !== item.block_id));
  }

  function accept() {
    const lines = answer
      .split(/\n+/)
      .map((text) => text.trim())
      .filter(Boolean);
    collabRef.current?.insertParagraphs(lines);
    setAnswer("");
    setMeta(null);
  }

  const indexLabel = liveIndex
    ? liveIndex
    : !page
    ? "Loading"
    : page.vector_ready
      ? `Vectors ready · ${page.chunk_count} chunks · ${ago(page.indexed_at)}`
      : `${page.index_status} · ${page.chunk_count} chunks`;

  return (
    <div className="flex h-full">
      <article
        className="relative min-w-0 flex-1 overflow-y-auto px-12 py-8"
        onDragOver={(event) => {
          event.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(event) => {
          event.preventDefault();
          setDragging(false);
          if (event.dataTransfer.files.length) void sendFiles(event.dataTransfer.files, "attach");
        }}
      >
        {dragging && <div className="pointer-events-none absolute inset-3 z-10 flex items-center justify-center rounded-3xl border-2 border-dashed border-[#5b4dff] bg-white/80 text-sm text-[#5b4dff]">Drop a PDF, Word, PowerPoint, or Markdown file</div>}
        <span className="inline-flex items-center gap-1 rounded-full bg-amber-50 px-2 py-1 text-xs font-medium text-amber-700">{page?.icon} {page?.properties.status || "Draft"}</span>
        <input
          value={page?.title ?? ""}
          onChange={(event) => setPage((current) => (current ? { ...current, title: event.target.value } : current))}
          onBlur={(event) => void rename(event.target.value)}
          className="mt-3 w-full bg-transparent text-4xl font-semibold tracking-tight outline-none"
        />
        <div className="mt-4 grid max-w-xl grid-cols-[120px_1fr] gap-y-2 text-sm">
          <span className="text-stone-400">Owner</span>
          <span className="font-medium">{page?.owner_name || "—"}</span>
          <span className="text-stone-400">Index</span>
          <span className={page?.vector_ready ? "text-emerald-600" : "text-amber-600"}>{indexLabel}</span>
          <span className="text-stone-400">Sync</span>
          <span>{live ? "Live" : "Connecting"}</span>
          <span className="text-stone-400">Tags</span>
          <span className="space-x-1 text-xs">
            {(page?.properties.tags ?? []).map((tag) => (
              <i key={tag} className="rounded-md bg-[#f4f3fb] px-2 py-0.5 not-italic text-stone-500">{tag}</i>
            ))}
          </span>
        </div>
        {page?.index_error && <p className="mt-3 max-w-3xl text-sm text-rose-600">{page.index_error}</p>}
        <div className="mt-6 max-w-3xl">
          {page && (
            <CollabEditor
              key={pageId}
              ref={collabRef}
              workspaceId={workspaceId}
              pageId={pageId}
              blocks={blocks}
              tasks={tasks}
              canWrite={page.role !== "viewer"}
              onLive={setLive}
              onIndex={setLiveIndex}
              onReload={() => void load()}
              onCycle={(task) => void cycle(task)}
            />
          )}
          {blocks.filter((block) => block.content.pdf_page).map((block) => (
            <div key={block.id} data-pdf-page={block.content.pdf_page || undefined} className="hidden" />
          ))}
          {proposals.map((item) => (
            <ProposalCard key={item.block_id} item={item} onAccept={acceptProposal} onReject={rejectProposal} />
          ))}
        </div>
        {pending && <FileProgress name={pending.name} pct={pending.pct} />}
        <div className="relative mt-4 max-w-3xl">
          <div className="flex items-center gap-2">
            <button type="button" onClick={() => pagePicker.current?.click()} className="flex h-8 w-8 items-center justify-center rounded-lg text-stone-400 hover:bg-white" title="Attach a file">
              <Plus size={16} />
            </button>
            <input
              value={command}
              onChange={(event) => setCommand(event.target.value)}
              onKeyDown={(event) => {
                if (event.key !== "Enter") return;
                const match = COMMANDS.find((item) => command.trim() === item.command || command.trim().startsWith(item.command));
                if (!match || !pagePicker.current) return;
                event.preventDefault();
                pagePicker.current.accept = match.accept;
                pagePicker.current.click();
                setCommand("");
              }}
              placeholder="Type /file or /pdf, or drop a file"
              className="w-full bg-transparent text-sm text-stone-500 outline-none"
            />
          </div>
          {command.startsWith("/") && (
            <div className="absolute z-10 mt-1 w-56 rounded-xl border border-[#eceaf3] bg-white p-1 shadow-lg">
              {COMMANDS.filter((item) => item.command.startsWith(command.trim()) || command.trim().startsWith(item.command)).map((item) => (
                <button
                  key={item.command}
                  type="button"
                  onClick={() => {
                    if (!pagePicker.current) return;
                    pagePicker.current.accept = item.accept;
                    pagePicker.current.click();
                    setCommand("");
                  }}
                  className="block w-full rounded-lg px-3 py-2 text-left text-sm hover:bg-[#f6f5fb]"
                >
                  {item.command} <span className="text-stone-400">{item.label}</span>
                </button>
              ))}
            </div>
          )}
          <input
            ref={pagePicker}
            type="file"
            hidden
            onChange={(event) => {
              if (event.target.files?.length) void sendFiles(event.target.files, "attach");
              event.target.value = "";
            }}
          />
        </div>
        {answer && (
          <div className="mt-4 max-w-3xl rounded-2xl border border-violet-100 bg-violet-50/40 p-4">
            <div className="mb-2 flex items-center justify-between text-sm">
              <span className="font-medium text-[#5b4dff]">AI proposal</span>
              <span className="rounded-md bg-white px-2 py-0.5 text-xs text-stone-400">{meta?.model || "streaming"}{meta?.route ? ` · ${meta.route}` : ""}{meta?.cache_hit ? " · cache" : ""}</span>
            </div>
            <pre className="whitespace-pre-wrap rounded-xl bg-emerald-50 px-4 py-3 font-mono text-sm leading-6 text-emerald-800">{answer}</pre>
            <div className="mt-3 flex items-center gap-3 text-sm">
              <span className="text-stone-400">{meta ? `response ${meta.latency_ms} ms · first token ${meta.ttft_ms} ms · ${meta.tokens} tokens` : "Waiting for the model"}</span>
              <button type="button" onClick={() => { setAnswer(""); setMeta(null); }} className="ml-auto text-stone-500">Discard</button>
              <button type="button" onClick={() => void ask({ preventDefault() {} } as FormEvent, askMode)} className="rounded-lg bg-white px-3 py-1.5">Regenerate</button>
              {askMode === "answer" && <button type="button" onClick={() => void accept()} className="rounded-lg bg-[#5b4dff] px-3 py-1.5 text-white">Accept & Insert</button>}
            </div>
          </div>
        )}
        {error && <p className="mt-4 text-sm text-rose-600">{error}</p>}
      </article>
      <aside className="flex w-[340px] shrink-0 flex-col border-l border-[#eceaf3] bg-white">
        <div className="border-b border-[#eceaf3] px-4 py-3">
          <p className="text-sm font-semibold">AI Workspace</p>
          <p className="text-xs text-stone-400">Copilot answers from this page, then waits for Accept.</p>
        </div>
        <div className="flex-1 overflow-y-auto px-4 py-4 text-sm leading-6 text-stone-600">
          {answer ? <CitedText text={answer} citations={meta?.citations || []} onOpen={openCitation} /> : "Ask about the saved text on this page. The answer cites [Nguồn X] and waits before it changes a block."}
          {!!meta?.citations?.length && (
            <div className="mt-3 flex flex-wrap gap-2">
              {meta.citations.map((citation, index) => (
                <button key={`${citation.page_id}-${citation.source_id ?? index}`} type="button" onClick={() => openCitation(citation)} className="rounded-full bg-[#f6f5fb] px-2 py-1 text-xs text-[#5b4dff]">
                  Nguồn {citation.source_id ?? index + 1} · {citation.title}{citation.pdf_page ? ` · p.${citation.pdf_page}` : ""}
                </button>
              ))}
            </div>
          )}
        </div>
        <form onSubmit={ask} className="border-t border-[#eceaf3] p-3">
          {!!attachments.length && (
            <div className="mb-2 flex flex-wrap gap-1">
              {attachments.map((item) => (
                <span key={item.id} className="rounded-full bg-[#f6f5fb] px-2 py-1 text-[11px] text-stone-500">
                  {item.filename} · {fileBadge(item.status, item.chunkCount, item.error)}
                </span>
              ))}
            </div>
          )}
          <textarea value={prompt} onChange={(event) => setPrompt(event.target.value)} rows={3} placeholder="Ask about this page" className="w-full resize-none rounded-xl bg-[#f6f5fb] px-3 py-2 text-sm outline-none" />
          <div className="mt-2 flex items-center gap-2">
            <button type="button" onClick={() => contextPicker.current?.click()} className="flex h-9 w-9 items-center justify-center rounded-xl text-stone-400 hover:bg-[#f6f5fb]" title="Attach a reference file">
              <Paperclip size={16} />
            </button>
            <button type="submit" disabled={asking} className="flex-1 rounded-xl bg-[#5b4dff] py-2 text-sm text-white disabled:opacity-60">{asking ? "Streaming…" : "Ask"}</button>
            <button type="button" disabled={asking} onClick={() => void ask({ preventDefault() {} } as FormEvent, "edit")} className="rounded-xl bg-[#f4f3fb] px-3 py-2 text-sm text-[#1c1b29] disabled:opacity-60">Suggest edits</button>
          </div>
          <input
            ref={contextPicker}
            type="file"
            accept=".pdf,.docx,.pptx,.md,.markdown"
            hidden
            onChange={(event) => {
              if (event.target.files?.length) void sendFiles(event.target.files, "context");
              event.target.value = "";
            }}
          />
        </form>
      </aside>
    </div>
  );
}

function CitedText({ text, citations, onOpen }: { text: string; citations: Citation[]; onOpen: (citation: Citation) => void }) {
  const parts = text.split(/(\[Nguồn\s+\d+\])/g);
  return (
    <p className="whitespace-pre-wrap">
      {parts.map((part, index) => {
        const match = part.match(/^\[Nguồn\s+(\d+)\]$/);
        if (!match) return <span key={index}>{part}</span>;
        const source = Number(match[1]);
        const citation = citations.find((item) => item.source_id === source) || citations[source - 1];
        return (
          <button key={index} type="button" onClick={() => citation && onOpen(citation)} className="mx-0.5 rounded bg-white px-1 text-[#5b4dff]">
            {part}
          </button>
        );
      })}
    </p>
  );
}

function ProposalCard({ item, onAccept, onReject }: { item: Proposal; onAccept: (item: Proposal) => void; onReject: (item: Proposal) => void }) {
  return (
    <div className="mt-2 rounded-xl border border-violet-100 bg-white p-3 text-sm">
      <p className="text-xs text-stone-400">{item.reason || "Suggested replacement"}</p>
      <p className="mt-1 text-rose-700 line-through">{item.before}</p>
      <p className="mt-1 text-emerald-700">{item.after}</p>
      <div className="mt-2 flex gap-2">
        <button type="button" onClick={() => onAccept(item)} className="rounded-lg bg-[#5b4dff] px-2 py-1 text-xs text-white">Accept</button>
        <button type="button" onClick={() => onReject(item)} className="rounded-lg bg-[#f4f3fb] px-2 py-1 text-xs">Reject</button>
      </div>
    </div>
  );
}

function fileBadge(status: string, chunks: number, error?: string | null): string {
  if (status === "failed") return error || "Failed";
  if (status === "queued" || status === "parsing") return "Parsing…";
  if (chunks > 0) return `Indexed • ${chunks} chunks`;
  return "Indexing…";
}

function FileProgress({ name, pct }: { name: string; pct: number }) {
  return (
    <section className="mt-3 max-w-3xl rounded-2xl border border-[#eceaf3] bg-white px-4 py-3">
      <p className="truncate text-sm font-medium">{name}</p>
      <p className="text-xs text-stone-400">Uploading {pct}%</p>
      <div className="mt-2 h-1 rounded-full bg-[#f4f3fb]"><div className="h-1 rounded-full bg-[#5b4dff]" style={{ width: `${pct}%` }} /></div>
    </section>
  );
}
