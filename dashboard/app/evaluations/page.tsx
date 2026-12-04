"use client";

import { useState } from "react";

import { EvaluationHistory, EvaluationSummaryPanels } from "@/components/evaluations/evaluation-views";
import { PageHeader, WindowSelect } from "@/components/layout/app-shell";

export default function EvaluationsPage() {
  const [hours, setHours] = useState(24);
  return (
    <>
      <PageHeader
        title="Shadow evaluations"
        description="A sample of Fast-tier answers is graded asynchronously by the Frontier model as a judge. Scores are AI-judge estimates of quality, not human-verified truth."
        actions={<WindowSelect hours={hours} onChange={setHours} />}
      />
      <div className="flex flex-col gap-4">
        <EvaluationSummaryPanels hours={hours} />
        <EvaluationHistory />
      </div>
    </>
  );
}
