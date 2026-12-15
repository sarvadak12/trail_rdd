import {
  Archive,
  Camera,
  ClipboardList,
  History,
  Layers,
  MapPin,
  ScanSearch,
  TrendingUp,
} from "lucide-react";
import ReportFlowAnimation from "@/components/roadwatch/animations/ReportFlowAnimation";
import RoadMapAnimation from "@/components/roadwatch/animations/RoadMapAnimation";
import RoadHistoryAnimation from "@/components/roadwatch/animations/RoadHistoryAnimation";

export const BRAND = {
  name: "RoadWatch",
  tagline: "Smarter Roads. Safer Journeys. Better Cities.",
};

export const MEDIA = {
  // Stored in frontend/public so the home page never depends on an outside server.
  hero: "/hero-road-2560.jpg",
  heroSmall: "/hero-road-1280.jpg",
  analysis: "/analysis-section.svg",   // original technical illustration, stored in frontend/public
  report: "https://media.base44.com/images/public/6ac642d1902df59a2cd48236/57b08c760_generated_image.png",
};

export const NAV_LINKS = [
  { label: "Overview", to: "/#coverage", id: "coverage" },
  { label: "Detection", to: "/#damage-types", id: "damage-types" },
  { label: "How it works", to: "/#process", id: "process" },
];

export const APP_LINKS = [
  { label: "Analyze a road", to: "/upload" },
  { label: "Live camera", to: "/camera" },
  { label: "Road map", to: "/map" },
  { label: "Road history", to: "/public/road-history" },
  { label: "Deterioration tracking", to: "/deterioration-tracking" },
  { label: "Road reports", to: "/reports" },
  { label: "Report road damage", to: "/report-road-damage" },
];

export const HERO_BENEFITS = [
  { label: "Pothole and crack detection", Icon: ScanSearch },
  { label: "Reports linked to a location", Icon: MapPin },
  { label: "Road condition over time", Icon: TrendingUp },
];

export const COVERAGE_ITEMS = [
  { title: "Road Damage", text: "Find potholes and different types of cracks." },
  { title: "Locations", text: "See where reported problems are." },
  { title: "Past Reports", text: "Look back at what has already been reported." },
  { title: "Changes Over Time", text: "See how road conditions change." },
];

export const FEATURE_CARDS = [
  {
    title: "Road Reports",
    text: "Browse every inspection on record, each with its photograph, detected defects and condition score.",
    Icon: ClipboardList,
    to: "/reports",
    cta: "Browse reports",
    Animation: ReportFlowAnimation,
  },
  {
    title: "Road Map",
    text: "See every reported defect plotted by location and identify the stretches that need attention first.",
    Icon: MapPin,
    to: "/map",
    cta: "Explore the map",
    Animation: RoadMapAnimation,
  },
  {
    title: "Road History",
    text: "Follow each road's condition over time and spot deterioration before it becomes a hazard.",
    Icon: History,
    to: "/public/road-history",
    cta: "Trace road history",
    Animation: RoadHistoryAnimation,
  },
];

export const FOUR_STEPS = [
  { n: "01", title: "Take a Look", text: "Upload an image of the road you want to check." },
  { n: "02", title: "Find the Damage", text: "RoadWatch sends the image to the connected AI analysis service." },
  { n: "03", title: "See Where It Is", text: "Connect the report with its location." },
  { n: "04", title: "Keep an Eye on It", text: "Follow previous reports and changes over time." },
];

export const ANALYSIS_FEATURES = [
  { title: "Effortless inspection", text: "One road photograph is all it takes. No specialist equipment required.", Icon: Camera },
  { title: "Multi-class detection", text: "Distinguishes potholes from longitudinal, transverse and alligator cracking.", Icon: Layers },
  { title: "Transparent results", text: "Each defect is outlined on the image with its severity and the model's confidence.", Icon: ScanSearch },
  { title: "Historical record", text: "Reports are geotagged and archived, so deterioration can be tracked over time.", Icon: Archive },
];

export const FAQ_ITEMS = [
  {
    question: "What is RoadWatch?",
    answer:
      "RoadWatch is a road condition monitoring platform. It helps you check road images for visible damage, record problems you come across, and keep track of how road conditions change over time.",
  },
  {
    question: "What kind of road damage can it find?",
    answer:
      "Potholes, longitudinal cracks, transverse cracks, alligator cracks, and other surface damage that does not fit into those categories.",
  },
  {
    question: "How does road image analysis work?",
    answer:
      "You upload an image of a road. RoadWatch sends it to the connected analysis service, which looks for visible damage and returns what it found. You see the result in the app.",
  },
  {
    question: "Can I report a damaged road?",
    answer:
      "Yes. Use the report form to share an image, the road location, and a short description. Reports are stored so they can be reviewed later.",
  },
  {
    question: "Can I see reported problems on a map?",
    answer:
      "Yes. The road map places reported problems on a map using the records available in your RoadWatch data.",
  },
  {
    question: "Can I look at previous road reports?",
    answer:
      "Yes. Road history collects past reports and detections so you can look through what has already been recorded.",
  },
  {
    question: "Can I see how road conditions change over time?",
    answer:
      "Deterioration tracking groups reports by day, week, month, or year, so you can see how conditions move over time.",
  },
];