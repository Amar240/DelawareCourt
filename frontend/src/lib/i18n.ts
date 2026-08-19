import type { Mode } from "@/types";

// Stage 8 scope, decided deliberately and narrower than it might look:
//
// This dictionary translates INTERFACE CHROME ONLY — every string this app
// itself authors: banner, composer, buttons, badges, panel labels, empty
// states. It does NOT translate:
//
//   - `response.text`, `response.disclaimer`, citation titles — anything
//     that came back from the API. The backend never translates either; it
//     returns whatever a corpus chunk or a fixed guardrail string actually
//     says, verbatim. Translating that on the frontend would be exactly the
//     "machine-translated legal content presented as authoritative" the
//     brief explicitly rules out — a mistranslated sentence in a fee amount
//     or a procedural deadline is a real, specific harm, not a rough edge.
//   - `BehindTheScenes` panel content. It's a developer/evaluator surface
//     (off by default, monospaced, explicitly not for the end-user audience
//     this whole app is designed around), not interface chrome in the
//     brief's sense — only its collapsible trigger label is translated here.
//
// So when a user writes a question in Spanish, "responds in Spanish" can
// only honestly mean: if the best-matching corpus chunk happens to already
// be a Spanish-language source page (this site marks those with a
// `-spanish` filename, exactly mirrored by `isSpanishSource()` below), that
// authentic Spanish text is what's shown, with its real citation — never a
// translation. If only an English source matches, the English text is shown
// as-is, with an honest note next to its citation. `isSpanishSource()` is
// the mechanism that note depends on.
export type Locale = "en" | "es";

type Dict = Record<string, string>;

const EN: Dict = {
  "banner.title": "Delaware Courts Self-Help Assistant",
  "banner.subtitle": "Demo — not an official Delaware Courts service.",
  "banner.switchToSpanish": "Español",
  "banner.switchToEnglish": "English",

  "composer.label": "Ask a question about Delaware Courts self-help topics",
  "composer.placeholder":
    'For example: "what does PFA mean" or "how do I file a small claims case"',
  "composer.charsLeft": "{n} characters left",
  "composer.ask": "Ask",
  "composer.asking": "Asking…",

  "quickExit.button": "Exit this page",
  "quickExit.shortcutHint": "or press Shift 3×",
  "quickExit.honestyNote":
    "Leaves quickly but does not erase your history. If someone monitors this device,",
  "quickExit.honestyLinkText": "learn how to browse safely",

  "messages.empty":
    "Ask a question below to get started. Every answer here is grounded in the Delaware Courts' own pages, or says plainly when it isn't sure.",
  "messages.youAsked": "You asked:",
  "messages.busy": "Looking through Delaware Courts pages…",

  "sourceCard.seeSource": "See the source",
  "sourceCard.seeSourcesN": "See the {n} sources",
  "sourceCard.hideSource": "Hide the source",

  "citation.section": "Section:",
  "citation.viewFullPage": "View full page",
  "citation.englishSourceNote":
    "This source page is in English; it has not been translated.",

  "evidencePane.empty":
    "Sources appear here so you can check every answer against the court's own pages.",
  "evidencePane.sourcesFor": "Sources for",
  "evidencePane.ariaLabel": "Sources for the most recent answer",

  "whyStrip.confidence": "Confidence:",
  "whyStrip.confidenceHigh": "High",
  "whyStrip.confidenceMedium": "Medium",
  "whyStrip.exactGlossaryMatch": "Exact glossary match",
  "whyStrip.source": "Source:",

  "escalation.otherPlaces": "Other places to go:",

  "behindTheScenes.trigger": "Behind the scenes",

  "mode.definition": "Definition",
  "mode.retrieval": "From court pages",
  "mode.guidance": "Where to go",
  "mode.refusal": "Information, not advice",
  "privacy.link": "How your question is handled",
  "privacy.close": "Close",
  "privacy.loading": "Loading…",
  "privacy.unavailable":
    "Couldn't load the privacy notice. Please don't include names, case numbers, addresses, phone numbers, email addresses, dates of birth, Social Security numbers, or docket numbers in your question.",
  "mode.abstain": "Not sure",
  "mode.clarify": "Which courthouse?",
  "mode.system": "System notice",
  "mode.small_talk": "Assistant",

  "answerHeading": "{label} answer",

  "skipLink.label": "Skip to main content",
};

// Every EN key must have an ES counterpart — enforced at the bottom of this
// file rather than left to a missing-key fallback, so a string added to one
// side and forgotten on the other fails at build/dev time, not silently in
// front of a Spanish-speaking user.
const ES: Dict = {
  "banner.title": "Asistente de Autoayuda de los Tribunales de Delaware",
  "banner.subtitle":
    "Demostración — no es un servicio oficial de los Tribunales de Delaware.",
  "banner.switchToSpanish": "Español",
  "banner.switchToEnglish": "English",

  "composer.label":
    "Haga una pregunta sobre temas de autoayuda de los Tribunales de Delaware",
  "composer.placeholder":
    'Por ejemplo: "qué significa PFA" o "cómo presento un caso de reclamos menores"',
  "composer.charsLeft": "{n} caracteres restantes",
  "composer.ask": "Preguntar",
  "composer.asking": "Preguntando…",

  "quickExit.button": "Salir de esta página",
  "quickExit.shortcutHint": "o presione Shift 3 veces",
  "quickExit.honestyNote":
    "Esto sale rápidamente pero no borra su historial. Si alguien monitorea este dispositivo,",
  "quickExit.honestyLinkText": "aprenda a navegar de forma segura",

  "messages.empty":
    "Haga una pregunta abajo para comenzar. Cada respuesta aquí se basa en las propias páginas de los Tribunales de Delaware, o dice claramente cuando no está segura.",
  "messages.youAsked": "Usted preguntó:",
  "messages.busy": "Buscando en las páginas de los Tribunales de Delaware…",

  "sourceCard.seeSource": "Ver la fuente",
  "sourceCard.seeSourcesN": "Ver las {n} fuentes",
  "sourceCard.hideSource": "Ocultar la fuente",

  "citation.section": "Sección:",
  "citation.viewFullPage": "Ver la página completa",
  "citation.englishSourceNote":
    "Esta página fuente está en inglés; no ha sido traducida.",

  "evidencePane.empty":
    "Las fuentes aparecen aquí para que pueda verificar cada respuesta contra las propias páginas del tribunal.",
  "evidencePane.sourcesFor": "Fuentes para",
  "evidencePane.ariaLabel": "Fuentes de la respuesta más reciente",

  "whyStrip.confidence": "Confianza:",
  "whyStrip.confidenceHigh": "Alta",
  "whyStrip.confidenceMedium": "Media",
  "whyStrip.exactGlossaryMatch": "Coincidencia exacta del glosario",
  "whyStrip.source": "Fuente:",

  "escalation.otherPlaces": "Otros lugares donde acudir:",

  "behindTheScenes.trigger": "Detrás de escena",

  "mode.definition": "Definición",
  "mode.retrieval": "De las páginas del tribunal",
  "mode.guidance": "Dónde acudir",
  "mode.refusal": "Información, no asesoría legal",
  "privacy.link": "Cómo se maneja su pregunta",
  "privacy.close": "Cerrar",
  "privacy.loading": "Cargando…",
  "privacy.unavailable":
    "No se pudo cargar el aviso de privacidad. Por favor, no incluya nombres, números de caso, direcciones, números de teléfono, correos electrónicos, fechas de nacimiento, números de Seguro Social ni números de expediente.",
  "mode.abstain": "No estoy seguro",
  "mode.clarify": "¿Cuál tribunal?",
  "mode.system": "Aviso del sistema",
  "mode.small_talk": "Asistente",

  "answerHeading": "Respuesta: {label}",

  "skipLink.label": "Saltar al contenido principal",
};

const DICTS: Record<Locale, Dict> = { en: EN, es: ES };

if (import.meta.env.DEV) {
  const missing = Object.keys(EN).filter((key) => !(key in ES));
  if (missing.length > 0) {
    // Loud in dev, harmless in production: a key present in one locale and
    // not the other is exactly the bug this check exists to catch before a
    // Spanish-speaking user hits a blank string or an English fallback they
    // didn't ask for.
    console.error(`i18n: ES is missing keys present in EN: ${missing.join(", ")}`);
  }
}

/** Look up `key` in `locale`, with `{name}`-style interpolation from `vars`. */
export function t(
  locale: Locale,
  key: string,
  vars?: Record<string, string | number>,
): string {
  const value = DICTS[locale][key] ?? EN[key] ?? key;
  if (!vars) return value;
  return Object.entries(vars).reduce(
    (text, [name, val]) => text.replaceAll(`{${name}}`, String(val)),
    value,
  );
}

const MODE_KEY: Record<Mode, string> = {
  definition: "mode.definition",
  retrieval: "mode.retrieval",
  guidance: "mode.guidance",
  refusal: "mode.refusal",
  abstain: "mode.abstain",
  clarify: "mode.clarify",
  // Small talk gets its own label rather than "System notice" — a friendly
  // reply to "hello" is not a system condition.
  small_talk: "mode.small_talk",
  blocked_input: "mode.system",
  blocked_rate_limit: "mode.system",
  service_unavailable: "mode.system",
};

/** Localized badge text for a response mode — the one place that reads
 * both `lib/modes.ts` (colors) and this dictionary (text) together. */
export function modeBadgeLabel(mode: Mode, locale: Locale): string {
  return t(locale, MODE_KEY[mode]);
}

// Mirrors ingest.extractor.derive_language()'s exact rule (config.py,
// contract §1): `-spanish` in the filename, case-insensitive, nothing more
// elaborate. Replicated here rather than added to the API response because
// it's a stable, documented, contract-pinned convention — not a guess — and
// keeping it client-side needs no change to api/ or ingest/ for a fact this
// reliable to compute from the URL alone.
export function isSpanishSource(url: string): boolean {
  return url.toLowerCase().includes("-spanish");
}
