import React from "react";
import {
  Compass,
  Cpu,
  Crosshair,
  Feather,
  Layers,
  Layout,
  Radar,
  ShieldCheck,
  Sparkles,
  Wrench,
} from "lucide-react";

export function RoleIcon({ name, size = 19 }: { name: string; size?: number }) {
  switch (name) {
    case "compass":
      return <Compass size={size} />;
    case "radar":
      return <Radar size={size} />;
    case "layers":
      return <Layers size={size} />;
    case "layout":
      return <Layout size={size} />;
    case "cpu":
      return <Cpu size={size} />;
    case "wrench":
      return <Wrench size={size} />;
    case "feather":
      return <Feather size={size} />;
    case "shield":
      return <ShieldCheck size={size} />;
    case "spark":
      return <Sparkles size={size} />;
    case "crosshair":
      return <Crosshair size={size} />;
    default:
      return <Cpu size={size} />;
  }
}
