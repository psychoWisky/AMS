import { useQuery } from "@tanstack/react-query";
import { api } from "@/services/api";

export interface ActionItem {
  module: string; module_label: string; id: string; title: string; student_name: string | null; student_roll: string | null;
  current_stage: string | null; href: string; is_new: boolean; returned: boolean;
}

// Work waiting on the signed-in user, from the Request Tracker. Same query key the dashboard summary card uses.
export function useActionItems() {
  const { data } = useQuery<{ action: ActionItem[]; action_total: number }>({
    queryKey: ["ams-requests", "summary"],
    queryFn: async () => (await api.get("/requests/summary")).data,
    refetchInterval: 60_000,
    staleTime: 0, refetchOnMount: "always",   // the global 5-minute cache kept an item that had just been acted on
  });
  const items = data?.action ?? [];
  // Each item counts against the sidebar entry whose href is its longest prefix, so a parent route never double-counts.
  function countsFor(navHrefs: string[]): Record<string, number> {
    const out: Record<string, number> = {};
    for (const it of items) {
      const path = it.href.split("?")[0];
      const match = navHrefs.filter((h) => path === h || path.startsWith(h + "/")).sort((a, b) => b.length - a.length)[0];
      if (match) out[match] = (out[match] ?? 0) + 1;
    }
    return out;
  }
  return { items, total: data?.action_total ?? 0, countsFor };
}
