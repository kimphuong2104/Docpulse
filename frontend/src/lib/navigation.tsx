"use client";

import NextLink from "next/link";
import { useParams as useNextParams, usePathname, useRouter } from "next/navigation";
import type { ComponentProps, ReactNode } from "react";

type LinkProps = Omit<ComponentProps<typeof NextLink>, "href"> & {
  to?: string;
  href?: string;
  children?: ReactNode;
};

export function Link({ to, href, ...props }: LinkProps) {
  return <NextLink href={to || href || "/"} {...props} />;
}

export function useNavigate() {
  const router = useRouter();
  return (path: string) => router.push(path);
}

export function useParams(): Record<string, string> {
  const params = useNextParams();
  const flat: Record<string, string> = {};
  for (const [key, value] of Object.entries(params)) {
    flat[key] = Array.isArray(value) ? value[0] || "" : value || "";
  }
  return flat;
}

export { usePathname };
