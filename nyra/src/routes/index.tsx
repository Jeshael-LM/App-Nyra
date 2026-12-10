import { createFileRoute } from "@tanstack/react-router";
import { NyraApp } from "@/components/cirrus/app";

export const Route = createFileRoute("/")({ component: NyraApp });
