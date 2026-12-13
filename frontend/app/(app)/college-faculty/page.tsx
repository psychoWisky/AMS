"use client";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Loader2, Search, UserCog } from "lucide-react";
import { api } from "@/services/api";

interface Row { id: string; full_name: string; email: string; designation: string | null; department_name: string | null; mobile: string | null }

// Read-only list of the faculty of the signed-in Dean's own college (the backend scopes it; a Dean has no edit rights here).
export default function CollegeFacultyPage() {
  const [q, setQ] = useState("");
  const { data = [], isLoading } = useQuery<Row[]>({ queryKey: ["ams-college-faculty"], queryFn: async () => (await api.get("/auth/users", { params: { role: "faculty" } })).data });
  const rows = data.filter((r) => !q.trim() || `${r.full_name} ${r.email} ${r.department_name ?? ""} ${r.designation ?? ""}`.toLowerCase().includes(q.trim().toLowerCase()));
  return (
    <div className="p-6 max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold text-gray-900 flex items-center gap-2 mb-1"><UserCog size={22} /> College Faculty</h1>
      <p className="text-gray-700 mb-4">The faculty of your college. Read-only.</p>
      <div className="relative mb-4 max-w-sm"><Search size={16} className="absolute left-3 top-3 text-gray-500" />
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search name, email, department" className="w-full pl-9 pr-3 py-2 border border-gray-300 rounded-xl" /></div>
      {isLoading ? <Loader2 className="animate-spin text-gray-600" /> : (
        <div className="overflow-auto bg-white rounded-2xl border border-gray-200">
          <table className="w-full text-sm">
            <thead className="bg-gray-50"><tr>{["Name", "Designation", "Department", "Email", "Mobile"].map((h) => <th key={h} className="px-4 py-3 text-left font-semibold text-gray-700">{h}</th>)}</tr></thead>
            <tbody>{rows.map((r) => (
              <tr key={r.id} className="border-t border-gray-100"><td className="px-4 py-3 font-semibold">{r.full_name}</td><td className="px-4 py-3">{r.designation ?? "—"}</td>
                <td className="px-4 py-3">{r.department_name ?? "—"}</td><td className="px-4 py-3">{r.email}</td><td className="px-4 py-3">{r.mobile ?? "—"}</td></tr>
            ))}{rows.length === 0 && <tr><td colSpan={5} className="px-4 py-6 text-center text-gray-600">No faculty found.</td></tr>}</tbody>
          </table>
        </div>
      )}
    </div>
  );
}
