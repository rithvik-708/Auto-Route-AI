"use client";

import { PageHeader } from "@/components/layout/app-shell";
import { ChaosPanel, ShadowEvalControls, ThresholdControls } from "@/components/settings/settings-forms";

export default function SettingsPage() {
  return (
    <>
      <PageHeader
        title="Settings & chaos"
        description="Operational controls. Every action goes through the authenticated admin API and is rate limited."
      />
      <div className="grid gap-4 xl:grid-cols-2">
        <div className="xl:col-span-2">
          <ChaosPanel />
        </div>
        <ThresholdControls />
        <ShadowEvalControls />
      </div>
    </>
  );
}
