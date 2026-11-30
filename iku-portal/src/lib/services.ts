export type ServiceState = "online" | "offline";

export type MonitoredService = {
  id: "nextcloud" | "n8n" | "lfm3";
  name: string;
  description: string;
  url: string;
  probeUrl: string;
  label: string;
  icon: "cloud" | "boxes" | "cpu";
};

import serviceCatalog from "@/data/services.json";

const publicHost = process.env.IKU_PRIVATE_SERVICE_HOST ?? "vps-4e5174e4.tail2931da.ts.net";
const probeUrls: Record<MonitoredService["id"], string> = {
  nextcloud: process.env.NEXTCLOUD_HEALTH_URL ?? "http://nextcloud.iku.svc.cluster.local/status.php",
  n8n: process.env.N8N_HEALTH_URL ?? "http://n8n.iku.svc.cluster.local:5678/healthz",
  lfm3: process.env.LFM3_HEALTH_URL ?? "http://lfm3-api.iku.svc.cluster.local:8080/health",
};

const services: MonitoredService[] = serviceCatalog.services
  .filter((service) => service.portalVisible)
  .map((service) => {
    if (!(service.id in probeUrls)) throw new Error(`Missing server health probe for ${service.id}`);
    const id = service.id as MonitoredService["id"];
    return {
      id,
      name: service.name,
      description: service.description,
      url: `https://${publicHost}:${service.port}/`,
      probeUrl: probeUrls[id],
      label: service.actionLabel,
      icon: service.icon as MonitoredService["icon"],
    };
  });

export async function getServiceStatus() {
  return Promise.all(services.map(async (service) => {
    try {
      const response = await fetch(service.probeUrl, {
        cache: "no-store",
        signal: AbortSignal.timeout(2500),
      });
      return { ...service, state: response.ok ? "online" as const : "offline" as const };
    } catch {
      return { ...service, state: "offline" as const };
    }
  }));
}
