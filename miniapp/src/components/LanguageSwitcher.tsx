import { useI18n } from "../i18n/i18n";
import { LANGUAGE_NAMES, LANGUAGES } from "../i18n/messages";

export function LanguageSwitcher({ onChoose }: { onChoose?: () => void } = {}) {
  const { language, setLanguage, t } = useI18n();
  return (
    <div className="lang-switcher" role="group" aria-label={t("lang.label")}>
      {LANGUAGES.map((code) => (
        <button
          key={code}
          type="button"
          className={code === language ? "lang-chip lang-chip--active" : "lang-chip"}
          aria-pressed={code === language}
          title={LANGUAGE_NAMES[code]}
          lang={code}
          onClick={() => {
            if (code === language) return;
            onChoose?.();
            setLanguage(code);
          }}
        >
          {code.toUpperCase()}
        </button>
      ))}
    </div>
  );
}
