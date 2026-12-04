"use client";

import { useState } from "react";

import { PageHeader, WindowSelect } from "@/components/layout/app-shell";
import { ProviderGrid } from "@/components/providers/provider-grid";

export default function ProvidersPage() {
  const [hours, setHours] = useState(24);
  return (
    <>
      <PageHeader
        title="Provider health"
        description="Circuit-breaker state and error counts from Redis (live window) plus served-request history from PostgreSQL. Updates on breaker and chaos events."
        actions={<WindowSelect hours={hours} onChange={setHours} />}
      />
      <ProviderGrid hours={hours} />
    </>
  );
}
