import { useQuery } from "@tanstack/react-query";

import { api, ApiError } from "@/api/client";
import type { components } from "@/api/schema";

export type Health = components["schemas"]["HealthOut"];

export const systemKeys = {
  all: ["system"] as const,
  health: () => [...systemKeys.all, "health"] as const,
};

export function useHealth() {
  return useQuery({
    queryKey: systemKeys.health(),
    queryFn: async (): Promise<Health> => {
      const { data, error, response } = await api.GET("/api/v1/health");
      if (data) return data;
      // 503 still carries a health body ("degraded"), which the page shows.
      if (response.status === 503 && error && "database" in error) return error;
      throw new ApiError(response.status, error && "code" in error ? error : undefined);
    },
    refetchInterval: 15_000,
  });
}
