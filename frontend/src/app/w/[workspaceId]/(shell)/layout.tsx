"use client";

import { Guard } from "@/app/guard";
import { WorkspaceShell } from "@/app/WorkspaceShell";

export default function ShellLayout({ children }: { children: React.ReactNode }) {
  return (
    <Guard>
      <WorkspaceShell>{children}</WorkspaceShell>
    </Guard>
  );
}
