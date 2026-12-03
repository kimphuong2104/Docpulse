"use client";

import { Node, mergeAttributes } from "@tiptap/core";
import Collaboration from "@tiptap/extension-collaboration";
import CollaborationCursor from "@tiptap/extension-collaboration-cursor";
import Placeholder from "@tiptap/extension-placeholder";
import TaskItem from "@tiptap/extension-task-item";
import TaskList from "@tiptap/extension-task-list";
import UniqueID from "@tiptap/extension-unique-id";
import { EditorContent, NodeViewWrapper, ReactNodeViewRenderer, useEditor, type NodeViewProps } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import { forwardRef, useContext, useEffect, useImperativeHandle, useMemo, useRef, useState, createContext } from "react";
import { IndexeddbPersistence } from "y-indexeddb";
import { applyAwarenessUpdate, encodeAwarenessUpdate, Awareness } from "y-protocols/awareness";
import * as Y from "yjs";
import { api, loadSession } from "../api/client";

export type SeedBlock = {
  id: string;
  type: string;
  content: {
    text?: string;
    checked?: boolean;
    view?: string;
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
  };
};

export type CollabFile = {
  blockId: string;
  id: string;
  filename: string;
  kind?: string;
  status?: string;
  byteSize?: number;
  chunkCount?: number;
};

export type CollabHandle = {
  insertFile: (file: CollabFile) => void;
  updateFile: (fileId: string, patch: Record<string, unknown>) => void;
  replaceText: (blockId: string, text: string) => void;
  insertParagraphs: (lines: string[]) => void;
};

type Task = { id: string; title: string; status: string; priority: string; area: string };

type Props = {
  workspaceId: string;
  pageId: string;
  blocks: SeedBlock[];
  tasks: Task[];
  canWrite: boolean;
  onLive: (live: boolean) => void;
  onIndex: (label: string) => void;
  onReload: () => void;
  onCycle: (task: Task) => void;
};

const STATUSES = ["Todo", "In Progress", "In Review", "Completed"];
const COLORS = ["#5b4dff", "#0f9f6e", "#d97706", "#e11d48", "#0284c7"];
const ID_TYPES = ["paragraph", "heading", "blockquote", "codeBlock", "callout", "horizontalRule", "fileAttachment", "databaseView", "listItem", "taskItem"];

const EditorContext = createContext<{ workspaceId: string; tasks: Task[]; onCycle: (task: Task) => void } | null>(null);

function colorFor(name: string): string {
  let hash = 0;
  for (const char of name) hash = (hash + char.charCodeAt(0)) % COLORS.length;
  return COLORS[hash] || COLORS[0];
}

function formatSize(bytes?: number): string {
  const size = bytes || 0;
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}

function kindLabel(kind?: string): string {
  if (kind === "docx") return "Word";
  if (kind === "pptx") return "PowerPoint";
  if (kind === "pdf") return "PDF";
  return "Markdown";
}

function fileBadge(status?: string, chunks?: number, error?: string): string {
  if (status === "failed") return error || "Failed";
  if (status === "queued" || status === "parsing") return "Parsing…";
  if ((chunks || 0) > 0) return `Indexed • ${chunks} chunks`;
  return "Indexing…";
}

function textOf(block: SeedBlock): string {
  return block.content.text || "";
}

function paragraph(text: string) {
  return text ? { type: "paragraph", content: [{ type: "text", text }] } : { type: "paragraph" };
}

function blocksToDoc(blocks: SeedBlock[]) {
  const content: Record<string, unknown>[] = [];
  let index = 0;
  while (index < blocks.length) {
    const block = blocks[index];
    if (block.type === "bullet" || block.type === "numbered" || block.type === "todo") {
      const kind = block.type;
      const items: Record<string, unknown>[] = [];
      while (index < blocks.length && blocks[index].type === kind) {
        const item = blocks[index];
        items.push(
          kind === "todo"
            ? { type: "taskItem", attrs: { id: item.id, checked: Boolean(item.content.checked) }, content: [paragraph(textOf(item))] }
            : { type: "listItem", attrs: { id: item.id }, content: [paragraph(textOf(item))] },
        );
        index += 1;
      }
      const list = kind === "bullet" ? "bulletList" : kind === "numbered" ? "orderedList" : "taskList";
      content.push({ type: list, content: items });
      continue;
    }
    content.push(oneBlock(block));
    index += 1;
  }
  return { type: "doc", content: content.length ? content : [{ type: "paragraph" }] };
}

function oneBlock(block: SeedBlock): Record<string, unknown> {
  const text = textOf(block);
  if (block.type === "heading1" || block.type === "heading2" || block.type === "heading3") {
    const level = Number(block.type.slice(-1));
    return { type: "heading", attrs: { id: block.id, level }, ...withText(text) };
  }
  if (block.type === "quote") return { type: "blockquote", attrs: { id: block.id }, content: [paragraph(text)] };
  if (block.type === "code") return { type: "codeBlock", attrs: { id: block.id }, ...withText(text) };
  if (block.type === "callout") return { type: "callout", attrs: { id: block.id }, ...withText(text) };
  if (block.type === "divider") return { type: "horizontalRule", attrs: { id: block.id } };
  if (block.type === "file") {
    return {
      type: "fileAttachment",
      attrs: {
        id: block.id,
        fileId: block.content.file_id || "",
        filename: block.content.filename || text,
        kind: block.content.kind || "",
        status: block.content.status || "",
        byteSize: block.content.byte_size || 0,
        chunkCount: block.content.chunk_count || 0,
        progress: block.content.progress || 0,
        error: block.content.error || "",
      },
    };
  }
  if (block.type === "database" || block.content.source === "tasks") {
    return {
      type: "databaseView",
      attrs: { id: block.id, view: block.content.view === "board" ? "board" : "table", label: text || "Tasks" },
    };
  }
  return { type: "paragraph", attrs: { id: block.id }, ...withText(text) };
}

function withText(text: string) {
  return text ? { content: [{ type: "text", text }] } : {};
}

const Callout = Node.create({
  name: "callout",
  group: "block",
  content: "inline*",
  defining: true,
  parseHTML: () => [{ tag: "aside[data-callout]" }],
  renderHTML: ({ HTMLAttributes }) => ["aside", mergeAttributes(HTMLAttributes, { "data-callout": "", class: "callout" }), 0],
});

function FileNode({ node }: NodeViewProps) {
  const ctx = useContext(EditorContext);
  const filename = String(node.attrs.filename || "File");
  const status = String(node.attrs.status || "");
  async function openFile() {
    const fileId = String(node.attrs.fileId || "");
    if (!fileId || !ctx) return;
    const response = await api(`/workspaces/${ctx.workspaceId}/files/${fileId}/url`);
    if (!response.ok) return;
    const body = (await response.json()) as { url: string };
    window.open(body.url, "_blank", "noopener,noreferrer");
  }
  return (
    <NodeViewWrapper className="my-3">
      <section className="rounded-2xl border border-[#eceaf3] bg-white px-4 py-3">
        <div className="flex items-center justify-between gap-3">
          <div className="min-w-0">
            <button type="button" onClick={() => void openFile()} className="block max-w-full truncate text-left text-sm font-medium">
              {filename}
            </button>
            <p className="text-xs text-stone-400">{formatSize(Number(node.attrs.byteSize || 0))} · {kindLabel(String(node.attrs.kind || ""))}</p>
          </div>
          <span className={`shrink-0 rounded-full px-2 py-1 text-xs ${status === "failed" ? "bg-rose-50 text-rose-600" : "bg-violet-50 text-[#5b4dff]"}`}>
            {fileBadge(status, Number(node.attrs.chunkCount || 0), String(node.attrs.error || ""))}
          </span>
        </div>
        {status !== "indexed" && status !== "failed" && (
          <div className="mt-2 h-1 rounded-full bg-[#f4f3fb]"><div className="h-1 rounded-full bg-[#5b4dff]" style={{ width: `${Number(node.attrs.progress || 15)}%` }} /></div>
        )}
      </section>
    </NodeViewWrapper>
  );
}

const FileAttachment = Node.create({
  name: "fileAttachment",
  group: "block",
  atom: true,
  addAttributes() {
    return {
      fileId: { default: "" },
      filename: { default: "" },
      kind: { default: "" },
      status: { default: "" },
      byteSize: { default: 0 },
      chunkCount: { default: 0 },
      progress: { default: 0 },
      error: { default: "" },
    };
  },
  parseHTML: () => [{ tag: "div[data-file]" }],
  renderHTML: ({ HTMLAttributes }) => ["div", mergeAttributes(HTMLAttributes, { "data-file": HTMLAttributes.fileId || "" })],
  addNodeView: () => ReactNodeViewRenderer(FileNode),
});

function DatabaseNode({ node, updateAttributes }: NodeViewProps) {
  const ctx = useContext(EditorContext);
  const tasks = ctx?.tasks || [];
  const view = node.attrs.view === "board" ? "board" : "table";
  const columns = STATUSES.filter((status) => tasks.some((task) => task.status === status));
  return (
    <NodeViewWrapper className="my-3">
      <section className="rounded-2xl border border-[#eceaf3] bg-white">
        <div className="flex items-center justify-between border-b border-[#eceaf3] px-4 py-3">
          <p className="font-medium">{String(node.attrs.label || "Tasks")}</p>
          <div className="flex gap-1 text-sm">
            <button type="button" onClick={() => updateAttributes({ view: "table" })} className={`rounded-lg px-3 py-1 ${view === "table" ? "bg-[#f4f3fb]" : ""}`}>Table View</button>
            <button type="button" onClick={() => updateAttributes({ view: "board" })} className={`rounded-lg px-3 py-1 ${view === "board" ? "bg-[#f4f3fb]" : ""}`}>Kanban Board</button>
          </div>
        </div>
        {view === "table" ? (
          <table className="w-full text-sm">
            <tbody>
              {tasks.map((task) => (
                <tr key={task.id} className="border-t border-[#f4f3fb]">
                  <td className="px-4 py-2">{task.title}</td>
                  <td className="px-2 text-stone-500">{task.priority}</td>
                  <td className="px-2">
                    <button type="button" onClick={() => ctx?.onCycle(task)} className="text-[#5b4dff]">{task.status}</button>
                  </td>
                  <td className="px-4 text-stone-400">{task.area}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <div className="grid grid-cols-2 gap-3 p-4">
            {columns.map((status) => (
              <div key={status}>
                <p className="text-xs text-stone-400">{status}</p>
                {tasks.filter((task) => task.status === status).map((task) => (
                  <button key={task.id} type="button" onClick={() => ctx?.onCycle(task)} className="mt-2 block w-full rounded-xl bg-[#f6f5fb] px-3 py-2 text-left text-sm">{task.title}</button>
                ))}
              </div>
            ))}
          </div>
        )}
      </section>
    </NodeViewWrapper>
  );
}

const DatabaseView = Node.create({
  name: "databaseView",
  group: "block",
  atom: true,
  addAttributes() {
    return {
      view: { default: "table" },
      label: { default: "Tasks" },
    };
  },
  parseHTML: () => [{ tag: "section[data-database]" }],
  renderHTML: ({ HTMLAttributes }) => ["section", mergeAttributes(HTMLAttributes, { "data-database": HTMLAttributes.view || "table" })],
  addNodeView: () => ReactNodeViewRenderer(DatabaseNode),
});

function bytesOf(value: unknown): Uint8Array {
  if (value instanceof ArrayBuffer) return new Uint8Array(value);
  return new Uint8Array();
}

function frame(kind: number, update: Uint8Array): Uint8Array {
  const next = new Uint8Array(update.length + 1);
  next[0] = kind;
  next.set(update, 1);
  return next;
}

export const CollabEditor = forwardRef<CollabHandle, Props>(function CollabEditor(props, ref) {
  const { workspaceId, pageId, blocks, tasks, canWrite, onLive, onIndex, onReload, onCycle } = props;
  const session = loadSession();
  const name = session?.user.display_name || "Member";
  const color = colorFor(name);
  const ydoc = useMemo(() => new Y.Doc(), [pageId]);
  const awareness = useMemo(() => new Awareness(ydoc), [ydoc]);
  const editorRef = useRef<ReturnType<typeof useEditor>>(null);
  const socketRef = useRef<WebSocket | null>(null);
  const canWriteRef = useRef(canWrite);
  const liveRef = useRef(onLive);
  const indexRef = useRef(onIndex);
  const reloadRef = useRef(onReload);
  const seeded = useRef(false);
  const [serverReady, setServerReady] = useState(false);
  const [idbReady, setIdbReady] = useState(false);
  const [serverHadState, setServerHadState] = useState(false);
  canWriteRef.current = canWrite;
  liveRef.current = onLive;
  indexRef.current = onIndex;
  reloadRef.current = onReload;

  const editor = useEditor(
    {
      immediatelyRender: false,
      editable: canWrite,
      extensions: [
        StarterKit.configure({ history: false, heading: { levels: [1, 2, 3] } }),
        TaskList,
        TaskItem.configure({ nested: false }),
        Callout,
        FileAttachment,
        DatabaseView,
        UniqueID.configure({ attributeName: "id", types: ID_TYPES }),
        Placeholder.configure({ placeholder: "Write on this page. Changes sync to everyone here." }),
        Collaboration.configure({ document: ydoc, field: "default" }),
        CollaborationCursor.configure({ provider: { awareness }, user: { name, color } }),
      ],
      editorProps: { attributes: { class: "docpulse-editor" } },
    },
    [ydoc, awareness],
  );
  editorRef.current = editor;

  useImperativeHandle(ref, () => ({
    insertFile(file) {
      editorRef.current?.chain().focus("end").insertContent({
        type: "fileAttachment",
        attrs: {
          id: file.blockId,
          fileId: file.id,
          filename: file.filename,
          kind: file.kind || "",
          status: file.status || "queued",
          byteSize: file.byteSize || 0,
          chunkCount: file.chunkCount || 0,
          progress: 0,
          error: "",
        },
      }).run();
    },
    updateFile(fileId, patch) {
      const current = editorRef.current;
      if (!current) return;
      current.commands.command(({ tr, state }) => {
        let found = false;
        state.doc.descendants((node, pos) => {
          if (node.type.name === "fileAttachment" && node.attrs.fileId === fileId) {
            tr.setNodeMarkup(pos, undefined, { ...node.attrs, ...patch });
            found = true;
          }
        });
        return found;
      });
    },
    replaceText(blockId, text) {
      const current = editorRef.current;
      if (!current) return;
      let range: { from: number; to: number } | null = null;
      current.state.doc.descendants((node, pos) => {
        if (range) return false;
        if (node.attrs.id === blockId && node.isTextblock) {
          range = { from: pos + 1, to: pos + node.nodeSize - 1 };
          return false;
        }
        return true;
      });
      if (!range) return;
      current.chain().focus().insertContentAt(range, text).run();
    },
    insertParagraphs(lines) {
      const content = lines.filter(Boolean).map((text) => ({ type: "paragraph", content: [{ type: "text", text }] }));
      if (!content.length) return;
      editorRef.current?.chain().focus("end").insertContent(content).run();
    },
  }));

  useEffect(() => {
    editor?.setEditable(canWrite);
  }, [editor, canWrite]);

  useEffect(() => {
    awareness.setLocalStateField("user", { name, color });
    const persistence = new IndexeddbPersistence(`docpulse:${pageId}`, ydoc);
    const onSynced = () => setIdbReady(true);
    persistence.on("synced", onSynced);
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${proto}//${location.host}/api/ws/${workspaceId}/pages/${pageId}`);
    socket.binaryType = "arraybuffer";
    const send = (kind: number, update: Uint8Array) => {
      if (socket.readyState === WebSocket.OPEN) socket.send(frame(kind, update));
    };
    const onUpdate = (update: Uint8Array, origin: unknown) => {
      if (origin === "remote" || !canWriteRef.current) return;
      send(0, update);
    };
    const onAwareness = ({ added, updated, removed }: { added: number[]; updated: number[]; removed: number[] }, origin: unknown) => {
      if (origin === "remote") return;
      const changed = added.concat(updated, removed);
      if (changed.length) send(1, encodeAwarenessUpdate(awareness, changed));
    };
    ydoc.on("update", onUpdate);
    awareness.on("update", onAwareness);
    socketRef.current = socket;
    socket.onopen = () => {
      const token = loadSession()?.access_token;
      if (token) socket.send(JSON.stringify({ type: "auth", token }));
    };
    socket.onmessage = (event) => {
      if (typeof event.data !== "string") {
        const bytes = bytesOf(event.data);
        if (!bytes.length) return;
        if (bytes[0] === 0) Y.applyUpdate(ydoc, bytes.slice(1), "remote");
        if (bytes[0] === 1) applyAwarenessUpdate(awareness, bytes.slice(1), "remote");
        return;
      }
      const message = JSON.parse(event.data) as { type?: string; yjs?: string; label?: string; status?: string; chunk_count?: number; file_id?: string };
      if (message.type === "ready") {
        liveRef.current(true);
        if (message.yjs) {
          Y.applyUpdate(ydoc, Uint8Array.from(atob(message.yjs), (char) => char.charCodeAt(0)), "remote");
          setServerHadState(true);
        }
        setServerReady(true);
      }
      if (message.type === "index_status") {
        const chunks = message.chunk_count;
        indexRef.current(chunks ? `${message.label || message.status} · ${chunks} chunks` : message.label || message.status || "");
        if (message.file_id) {
          editorRef.current?.commands.command(({ tr, state }) => {
            let found = false;
            state.doc.descendants((node, pos) => {
              if (node.type.name === "fileAttachment" && node.attrs.fileId === message.file_id) {
                tr.setNodeMarkup(pos, undefined, { ...node.attrs, status: message.status || node.attrs.status, chunkCount: chunks ?? node.attrs.chunkCount });
                found = true;
              }
            });
            return found;
          });
        }
        if (message.status === "indexed" || message.status === "failed") reloadRef.current();
      }
    };
    socket.onclose = () => liveRef.current(false);
    const ping = window.setInterval(() => {
      if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "ping" }));
    }, 15000);
    return () => {
      window.clearInterval(ping);
      ydoc.off("update", onUpdate);
      awareness.off("update", onAwareness);
      persistence.off("synced", onSynced);
      persistence.destroy();
      socketRef.current = null;
      socket.close();
      awareness.destroy();
      ydoc.destroy();
    };
  }, [awareness, pageId, workspaceId, ydoc]);

  useEffect(() => {
    if (!editor || !serverReady || !idbReady || seeded.current) return;
    const usable = blocks.filter((block) => block.content.pdf_page == null);
    const fragment = ydoc.getXmlFragment("default");
    if (fragment.length === 0 && usable.length && !serverHadState) {
      editor.commands.setContent(blocksToDoc(usable));
    } else if (canWrite && fragment.length > 0 && socketRef.current?.readyState === WebSocket.OPEN) {
      socketRef.current.send(frame(0, Y.encodeStateAsUpdate(ydoc)));
    }
    seeded.current = true;
  }, [blocks, canWrite, editor, idbReady, serverHadState, serverReady, ydoc]);

  return (
    <EditorContext.Provider value={{ workspaceId, tasks, onCycle }}>
      <div className="mb-3 flex flex-wrap gap-1 text-xs text-stone-500">
        <Tool label="Text" onClick={() => editor?.chain().focus().setParagraph().run()} />
        <Tool label="H1" onClick={() => editor?.chain().focus().toggleHeading({ level: 1 }).run()} />
        <Tool label="H2" onClick={() => editor?.chain().focus().toggleHeading({ level: 2 }).run()} />
        <Tool label="H3" onClick={() => editor?.chain().focus().toggleHeading({ level: 3 }).run()} />
        <Tool label="List" onClick={() => editor?.chain().focus().toggleBulletList().run()} />
        <Tool label="Numbered" onClick={() => editor?.chain().focus().toggleOrderedList().run()} />
        <Tool label="To-do" onClick={() => editor?.chain().focus().toggleTaskList().run()} />
        <Tool label="Quote" onClick={() => editor?.chain().focus().toggleBlockquote().run()} />
        <Tool label="Code" onClick={() => editor?.chain().focus().toggleCodeBlock().run()} />
        <Tool label="Callout" onClick={() => editor?.chain().focus().insertContent({ type: "callout", content: [{ type: "text", text: "Note" }] }).run()} />
        <Tool label="Divider" onClick={() => editor?.chain().focus().setHorizontalRule().run()} />
        <Tool label="Tasks" onClick={() => editor?.chain().focus().insertContent({ type: "databaseView", attrs: { view: "table", label: "Tasks" } }).run()} />
      </div>
      <EditorContent editor={editor} />
    </EditorContext.Provider>
  );
});

function Tool({ label, onClick }: { label: string; onClick: () => void }) {
  return (
    <button type="button" onClick={onClick} className="rounded-lg bg-white px-2 py-1 hover:bg-[#f4f3fb]">
      {label}
    </button>
  );
}
