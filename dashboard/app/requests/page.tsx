"use client";

import { useState } from "react";

import { PageHeader, WindowSelect } from "@/components/layout/app-shell";
import { RequestHistory } from "@/components/requests/request-tables";

export default function RequestsPage() {
  const [hours, setHours] = useState(24);
  return (
    <>
      <PageHeader
        title="Requests"
        description="Every inference request recorded by the gateway. Prompt snippets appear only when TELEMETRY_STORE_PROMPT_SNIPPET is enabled."
        actions={<WindowSelect hours={hours} onChange={setHours} />}
      />
      <RequestHistory hours={hours} />
    </>
  );
}
