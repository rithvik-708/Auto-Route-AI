"use client";

import { useState } from "react";

import { PageHeader, WindowSelect } from "@/components/layout/app-shell";
import { RoutingDistributionPanel, RoutingStatePanel, ThresholdHistoryPanels } from "@/components/routing/routing-views";

export default function RoutingPage() {
  const [hours, setHours] = useState(24);
  return (
    <>
      <PageHeader
        title="Adaptive routing"
        description="Prompts scoring at or above the threshold go to the Frontier tier. The controller lowers the threshold when the AI-judge estimate of Fast-tier quality falls below target, and raises it when quality is comfortably above. It is a heuristic, not a guarantee."
        actions={<WindowSelect hours={hours} onChange={setHours} />}
      />
      <div className="flex flex-col gap-4">
        <RoutingStatePanel />
        <div className="grid gap-4 xl:grid-cols-3">
          <div className="xl:col-span-2">
            <ThresholdHistoryPanels />
          </div>
          <RoutingDistributionPanel hours={hours} />
        </div>
      </div>
    </>
  );
}
