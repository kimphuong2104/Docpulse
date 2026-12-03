"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { loadSession } from "@/api/client";

export default function NotFound() {
  const router = useRouter();
  useEffect(() => {
    const session = loadSession();
    router.replace(session ? `/w/${session.workspace.slug}` : "/login");
  }, [router]);
  return null;
}
