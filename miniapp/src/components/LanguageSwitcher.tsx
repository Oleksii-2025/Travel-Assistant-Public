import { useI18n } from "../i18n/i18n";
import { LANGUAGE_NAMES, LANGUAGES, type Language } from "../i18n/messages";

/** Header switcher. What a choice does is up to the app: for a Telegram user it is saved in
 * the profile, for a website guest it changes the page only. */
export function LanguageSwitcher({ onChoose }: { onChoose: (language: Language) => void }) {
  const { language, t } = useI18n();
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
          onClick={() => onChoose(code)}
        >
          {code.toUpperCase()}
        </button>
      ))}
    </div>
  );
}
