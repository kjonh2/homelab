import navigation from "@/data/navigation.json";

export type PortalSection = {
  slug: string;
  label: string;
  description: string;
  icon: string;
};

type NavigationItem = {
  label: string;
  adminOnly?: boolean;
  portal?: { href: string; description: string; icon: string };
};

const items = navigation.items as Record<string, NavigationItem>;

export const portalNavigation = navigation.portalOrder.map((key) => {
  const item = items[key];
  if (!item?.portal) throw new Error(`Navigation item "${key}" has no portal template.`);
  return { key, ...item, ...item.portal };
});

export const portalSections: PortalSection[] = portalNavigation
  .filter((item) => item.href !== "/")
  .map((item) => ({
    slug: item.href.slice(1),
    label: item.label,
    description: item.description,
    icon: item.icon,
  }));

export const sectionBySlug = Object.fromEntries(
  portalSections.map((section) => [section.slug, section]),
) as Record<string, PortalSection>;
