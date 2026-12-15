import { Link, useLocation } from "react-router-dom";
import { Camera, UploadCloud } from "lucide-react";

// Switch between the two ways of analysing a road: an uploaded photo or the live camera.
const MODES = [
  { to: "/upload", label: "Upload a photo", Icon: UploadCloud },
  { to: "/camera", label: "Live camera", Icon: Camera },
];

export default function AnalyzeModeTabs() {
  const { pathname } = useLocation();
  return (
    <nav aria-label="Analysis mode" className="inline-flex rounded-full bg-primary/10 p-1">
      {MODES.map(({ to, label, Icon }) => {
        const active = pathname === to;
        return (
          <Link
            key={to}
            to={to}
            aria-current={active ? "page" : undefined}
            className={`inline-flex items-center gap-2 rounded-full px-5 py-2.5 text-sm font-semibold transition ${
              active ? "bg-primary text-primary-foreground shadow" : "text-primary hover:bg-primary/10"
            }`}
          >
            <Icon className="h-4 w-4" aria-hidden="true" />
            {label}
          </Link>
        );
      })}
    </nav>
  );
}
