"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useRole, useUser } from "@/stores/auth.store";
import { cn } from "@/lib/utils";
import { PanelLeftClose, PanelLeftOpen } from "lucide-react";
import Image from "next/image";
import { visibleNav } from "@/lib/navigation";
import { useActionItems } from "@/lib/use-action-items";

export const SIDEBAR_EXPANDED_PX = 280;
export const SIDEBAR_COLLAPSED_PX = 64;

// AMS sidebar for every role. Expanded: full labels — the sidebar is wider and a label that still doesn't fit wraps
// instead of being cut off. Collapsed: icons only, label as tooltip. The toggle sits at the top so it is always
// visible. Account actions (Switch Role, Change Password, Logout) live in the top bar (components/layouts/top-bar.tsx).
export function AMSSidebar({ collapsed, onToggle, onNavigate }: { collapsed: boolean; onToggle: () => void; onNavigate?: () => void }) {
  const pathname = usePathname();
  const role = useRole();
  const user = useUser();
  const items = visibleNav(role, user?.program_level);
  const counts = useActionItems().countsFor(items.map((i) => i.href));

  return (
    <aside style={{ width: collapsed ? SIDEBAR_COLLAPSED_PX : SIDEBAR_EXPANDED_PX }}
      className="fixed left-0 top-0 h-full bg-white border-r border-gray-200 z-40 flex flex-col overflow-hidden transition-all duration-200">
      {/* Brand + expand/collapse toggle */}
      <div className={cn("flex items-center h-16 border-b border-gray-200 shrink-0", collapsed ? "justify-center px-2" : "gap-3 px-4")}>
        {!collapsed && (
          <>
            <Image src="/avfu-logo.png" alt="AVFU logo" width={40} height={40} className="shrink-0" />
            <div className="flex-1 min-w-0">
              <p className="text-base font-bold text-[#1A1A2E]">AVFU AMS</p>
              <p className="text-sm text-gray-700">Academic System</p>
            </div>
          </>
        )}
        <button onClick={onToggle} aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"} title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
          aria-expanded={!collapsed}
          className="p-2 rounded-lg text-gray-600 hover:bg-gray-100 hover:text-[#0D6E6E] shrink-0">
          {collapsed ? <PanelLeftOpen size={20} /> : <PanelLeftClose size={20} />}
        </button>
      </div>

      <nav className="flex-1 overflow-y-auto overflow-x-hidden py-3 px-2" aria-label="Main navigation">
        {items.map((item) => {
          const active = pathname === item.href || pathname.startsWith(item.href + "/");
          const n = counts[item.href] ?? 0;
          return (
            <Link key={item.href} href={item.href} onClick={onNavigate} title={collapsed ? item.label : undefined}
              aria-current={active ? "page" : undefined}
              className={cn("group flex items-center gap-3 py-2.5 rounded-xl mb-0.5 transition-all relative",
                collapsed ? "justify-center px-0" : "px-3",
                active ? "bg-[#E6F4F4] text-[#0D6E6E] font-semibold" : "text-gray-700 hover:bg-gray-50 hover:text-[#0D6E6E]")}>
              {active && <div className="absolute left-0 top-1.5 bottom-1.5 w-1 rounded-full bg-[#0D6E6E]" />}
              <item.icon size={18} className={cn("shrink-0", active ? "text-[#0D6E6E]" : "text-gray-600 group-hover:text-[#0D6E6E]")} />
              {!collapsed && <span className="text-base leading-snug break-words min-w-0">{item.label}</span>}
              {n > 0 && (collapsed
                ? <span aria-label="Needs your action" className="absolute top-1.5 right-2 w-2.5 h-2.5 rounded-full bg-red-600" />
                : <span aria-label="Needs your action" className="ml-auto min-w-5 h-5 px-1.5 rounded-full bg-red-600 text-white text-xs font-bold flex items-center justify-center">{n}</span>)}
            </Link>
          );
        })}
      </nav>
    </aside>
  );
}
