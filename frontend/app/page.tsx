"use client";
import { useEffect, useState } from "react";
import Image from "next/image";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Loader2 } from "lucide-react";
import { useIsLoggedIn } from "@/stores/auth.store";

const LOGINS = [
  { href: "/login", label: "AMS Login", style: "bg-[#0D6E6E] text-white hover:bg-[#178F8F]" },
  { href: "/sap/login", label: "SAP Login", style: "bg-white text-[#0D6E6E] hover:bg-[#E6F4F4]" },
];

export default function Home() {
  const router = useRouter();
  const loggedIn = useIsLoggedIn();
  const [going, setGoing] = useState<string | null>(null);

  useEffect(() => { if (loggedIn) router.replace("/dashboard"); }, [loggedIn, router]);

  return (
    <main className="relative min-h-screen overflow-hidden bg-[#06302f] text-white flex flex-col items-center justify-center gap-6 text-center px-5 py-12">
      <div aria-hidden="true" className="absolute inset-0">
        <video src="/avfu-campus.mp4" autoPlay muted loop playsInline tabIndex={-1} className="absolute inset-0 h-full w-full object-cover motion-reduce:hidden" />
        <div className="absolute inset-0 bg-gradient-to-b from-black/70 via-[#06302f]/55 to-black/75" />
      </div>

        <span className="relative rounded-full bg-white p-2 shadow-2xl">
          <Image src="/avfu-logo.png" alt="AVFU logo" width={112} height={112} priority className="w-20 h-20 sm:w-28 sm:h-28" />
        </span>
      <div className="relative">
        <h1 className="text-2xl sm:text-4xl font-bold text-balance drop-shadow-lg">Assam Veterinary and Fishery University</h1>
        <p lang="as" className="mt-2 text-base sm:text-xl text-white/90 drop-shadow">অসম পশু চিকিৎসা আৰু মীন বিশ্ববিদ্যালয়</p>
      </div>

      <div className="relative mt-3 flex flex-wrap justify-center gap-4">
          {LOGINS.map((l) => (
            <Link key={l.href} href={l.href} onClick={() => setGoing(l.href)}
              className={`inline-flex w-36 items-center justify-center gap-2 rounded-full px-5 py-2.5 text-sm font-semibold shadow-xl transition hover:-translate-y-0.5 focus-visible:outline-4 focus-visible:outline-white ${l.style}`}>
              {going === l.href && <Loader2 size={16} className="animate-spin" aria-hidden="true" />}{l.label}
            </Link>
          ))}
      </div>
    </main>
  );
}
