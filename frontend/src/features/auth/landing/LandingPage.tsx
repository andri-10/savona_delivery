import { AlertTriangle, CheckCircle2, Loader2 } from "lucide-react";

import { useHealth } from "@/api/queries/system";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { formatDateTime } from "@/lib/format";

export function LandingPage() {
  return (
    <div className="flex flex-col gap-6">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight">Robot parcel delivery</h1>
        <p className="text-muted-foreground mt-2 max-w-prose">
          Parcels for the Savona Campus are delivered from the depot to your building by
          autonomous robots. Sign-in for couriers, customers and admins arrives in the next
          release.
        </p>
      </div>
      <SystemStatusCard />
    </div>
  );
}

function SystemStatusCard() {
  const health = useHealth();

  return (
    <Card className="max-w-md">
      <CardHeader>
        <CardTitle>System status</CardTitle>
        <CardDescription>Live check of the delivery backend.</CardDescription>
      </CardHeader>
      <CardContent>
        {health.isPending ? (
          <p className="text-muted-foreground flex items-center gap-2" role="status">
            <Loader2 className="animate-spin" /> Checking…
          </p>
        ) : health.isError ? (
          <div className="flex flex-col items-start gap-3" role="alert">
            <p className="flex items-center gap-2 text-destructive">
              <AlertTriangle /> Backend unreachable: {health.error.message}
            </p>
            <Button variant="outline" size="sm" onClick={() => health.refetch()}>
              Retry
            </Button>
          </div>
        ) : (
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            <dt className="text-muted-foreground">Backend</dt>
            <dd className="flex items-center gap-1.5 font-medium">
              {health.data.status === "ok" ? (
                <CheckCircle2 className="size-4 text-primary" />
              ) : (
                <AlertTriangle className="size-4 text-destructive" />
              )}
              {health.data.status === "ok" ? "Operational" : "Degraded"}
            </dd>
            <dt className="text-muted-foreground">Database</dt>
            <dd>{health.data.database === "ok" ? "Connected" : "Down"}</dd>
            <dt className="text-muted-foreground">Robots</dt>
            <dd>{health.data.robot_mode === "fake" ? "Simulated" : health.data.robot_mode}</dd>
            <dt className="text-muted-foreground">Version</dt>
            <dd>{health.data.version}</dd>
            <dt className="text-muted-foreground">Checked</dt>
            <dd>{formatDateTime(health.data.time)}</dd>
          </dl>
        )}
      </CardContent>
    </Card>
  );
}
