"use client";

import { useState } from "react";

import { PageHeader, WindowSelect } from "@/components/layout/app-shell";
import { CostPanel, LatencyPanel, ModelDistributionPanel } from "@/components/overview/overview-panels";
import { LiveRequestStream } from "@/components/requests/request-tables";

export default function OverviewPage() {
  const [hours, setHours] = useState(24);
  return (
    <>
      <PageHeader
        title="Control Room"
        description="Cost, routing, latency and live traffic of the adaptive inference gateway. All figures come from gateway telemetry."
        actions={<WindowSelect hours={hours} onChange={setHours} />}
      />
      <div className="grid gap-4 xl:grid-cols-3">
        <div className="xl:col-span-2">
          <CostPanel hours={hours} />
        </div>
        <ModelDistributionPanel hours={hours} />
        <div className="xl:col-span-3">
          <LatencyPanel hours={hours} />
        </div>
        <div className="xl:col-span-3">
          <LiveRequestStream />
        </div>
      </div>
    </>
  );
}
