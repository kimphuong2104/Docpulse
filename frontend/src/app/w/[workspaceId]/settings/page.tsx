"use client";

import { Guard } from "@/app/guard";
import { Settings } from "@/screens/Settings";

export default function SettingsPage() {
  return (
    <Guard>
      <Settings />
    </Guard>
  );
}
