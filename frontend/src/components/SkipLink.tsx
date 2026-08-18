import { useLocale } from "@/hooks/useLocale";

export function SkipLink() {
  const { t } = useLocale();
  return (
    <a href="#main" className="skip-link">
      {t("skipLink.label")}
    </a>
  );
}
