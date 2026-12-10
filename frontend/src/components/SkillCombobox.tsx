import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import type {
  ChangeEvent,
  CSSProperties,
  FocusEvent,
  KeyboardEvent,
  PointerEvent as ReactPointerEvent,
  ReactElement,
} from "react";

export type ActionOptionKind = "custom" | "skill" | "preset" | "tool";

/**
 * One entry in a step's Action list. `key` is kind-qualified (`skill:<id>`,
 * `preset:<slug>`) so a Skill and a Preset that share an id stay distinct.
 */
export interface ActionOption {
  key: string;
  kind: ActionOptionKind;
  id: string;
  label: string;
  description?: string;
  badges?: readonly string[];
}

export interface SkillComboboxProps {
  /** Key of the committed selection. Typing a search never changes it. */
  value: string;
  /** The committed entry, shown even when it is missing from `options`. */
  selectedOption?: ActionOption | null | undefined;
  options: readonly ActionOption[];
  onChange: (option: ActionOption) => void;
  /** Catalog loading or failure text shown with the list. */
  statusMessage?: string | undefined;
  placeholder?: string | undefined;
  inputId?: string | undefined;
  dataStepField?: string | undefined;
  dataStepIndex?: string | undefined;
  ariaLabel?: string | undefined;
  describedBy?: string | undefined;
  inputClassName?: string | undefined;
}

const LINKED_SKILL_DESCRIPTION_SELECTOR = '[data-testid^="skill-schema-fallback-"]';

/** Label prefix matches first, then label/id matches, then description matches. */
export function filterActionOptions(
  options: readonly ActionOption[],
  query: string,
): ActionOption[] {
  const trimmed = query.trim().toLowerCase();
  if (!trimmed) {
    return [...options];
  }
  const startsWith: ActionOption[] = [];
  const includes: ActionOption[] = [];
  const described: ActionOption[] = [];
  for (const option of options) {
    const label = option.label.toLowerCase();
    if (label.startsWith(trimmed)) {
      startsWith.push(option);
    } else if (label.includes(trimmed) || option.id.toLowerCase().includes(trimmed)) {
      includes.push(option);
    } else if ((option.description || "").toLowerCase().includes(trimmed)) {
      described.push(option);
    }
  }
  return [...startsWith, ...includes, ...described];
}

export function SkillCombobox({
  value,
  selectedOption,
  options,
  onChange,
  statusMessage,
  placeholder,
  inputId,
  dataStepField,
  dataStepIndex,
  ariaLabel,
  describedBy,
  inputClassName,
}: SkillComboboxProps): ReactElement {
  const [isOpen, setIsOpen] = useState<boolean>(false);
  // null while the input shows the committed selection rather than a search.
  const [query, setQuery] = useState<string | null>(null);
  const [highlightedIndex, setHighlightedIndex] = useState<number>(-1);
  const [isDescriptionHovered, setIsDescriptionHovered] = useState<boolean>(false);
  const [isDescriptionFocused, setIsDescriptionFocused] = useState<boolean>(false);
  const isDescriptionOpen = isDescriptionHovered || isDescriptionFocused;
  const [hasLinkedDescription, setHasLinkedDescription] = useState<boolean>(false);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const linkedDescriptionRef = useRef<HTMLElement | null>(null);
  const isDescriptionOpenRef = useRef<boolean>(isDescriptionOpen);
  const generatedListId = useId();
  const listboxId = `${generatedListId}-listbox`;
  const linkedDescriptionId = `${generatedListId}-description`;

  const committed =
    options.find((option) => option.key === value) || selectedOption || null;
  const committedText = committed?.kind === "custom" ? "" : committed?.label ?? "";
  const idlePlaceholder = committed?.kind === "custom" ? committed.label : placeholder;
  const filteredOptions = useMemo(
    () => filterActionOptions(options, query ?? ""),
    [options, query],
  );
  const selectedIndex = filteredOptions.findIndex((option) => option.key === value);

  useEffect(() => {
    setIsDescriptionHovered(false);
    setIsDescriptionFocused(false);
  }, [value]);

  const restoreLinkedDescription = useCallback(
    (linkedDescription: HTMLElement | null): void => {
      if (!linkedDescription) {
        return;
      }
      linkedDescription.hidden = false;
      linkedDescription.removeAttribute("aria-live");
      if (linkedDescription.id === linkedDescriptionId) {
        linkedDescription.removeAttribute("id");
      }
    },
    [linkedDescriptionId],
  );

  const syncLinkedDescription = useCallback((): void => {
    const container = containerRef.current;
    if (!container) {
      setHasLinkedDescription(false);
      restoreLinkedDescription(linkedDescriptionRef.current);
      linkedDescriptionRef.current = null;
      return;
    }
    const field = container.closest(".field");
    const candidate = field?.nextElementSibling;
    const linkedDescription =
      candidate instanceof HTMLElement &&
      candidate.matches(LINKED_SKILL_DESCRIPTION_SELECTOR)
        ? candidate
        : null;

    if (!linkedDescription) {
      setHasLinkedDescription(false);
      restoreLinkedDescription(linkedDescriptionRef.current);
      linkedDescriptionRef.current = null;
      return;
    }

    if (
      linkedDescriptionRef.current &&
      linkedDescriptionRef.current !== linkedDescription
    ) {
      restoreLinkedDescription(linkedDescriptionRef.current);
    }

    linkedDescriptionRef.current = linkedDescription;
    linkedDescription.id = linkedDescriptionId;
    linkedDescription.hidden = !isDescriptionOpenRef.current;
    linkedDescription.setAttribute("aria-live", "polite");
    setHasLinkedDescription(true);
  }, [linkedDescriptionId, restoreLinkedDescription]);

  useEffect(() => {
    syncLinkedDescription();
    const field = containerRef.current?.closest(".field");
    const panel = field?.parentElement;
    if (!panel) {
      return undefined;
    }

    const observer = new MutationObserver(() => {
      syncLinkedDescription();
    });
    observer.observe(panel, { childList: true });

    return () => {
      observer.disconnect();
    };
  }, [syncLinkedDescription]);

  useEffect(() => {
    isDescriptionOpenRef.current = isDescriptionOpen;
    if (linkedDescriptionRef.current) {
      linkedDescriptionRef.current.hidden = !isDescriptionOpen;
    }
  }, [isDescriptionOpen]);

  useEffect(() => {
    return () => {
      restoreLinkedDescription(linkedDescriptionRef.current);
      linkedDescriptionRef.current = null;
    };
  }, [restoreLinkedDescription]);

  const close = useCallback((): void => {
    setIsOpen(false);
    setQuery(null);
  }, []);

  useEffect(() => {
    if (!isOpen) {
      return;
    }
    const handlePointerDown = (event: PointerEvent | MouseEvent): void => {
      const container = containerRef.current;
      if (!container) {
        return;
      }
      const target = event.target as Node | null;
      if (target && !container.contains(target)) {
        close();
      }
    };
    document.addEventListener("pointerdown", handlePointerDown, true);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown, true);
    };
  }, [close, isOpen]);

  useEffect(() => {
    if (!isOpen) {
      setHighlightedIndex(-1);
    }
  }, [isOpen]);

  useEffect(() => {
    if (highlightedIndex >= filteredOptions.length) {
      setHighlightedIndex(filteredOptions.length - 1);
    }
  }, [filteredOptions.length, highlightedIndex]);

  const handleInputChange = useCallback(
    (event: ChangeEvent<HTMLInputElement>) => {
      const nextQuery = event.target.value;
      setQuery(nextQuery);
      setIsOpen(true);
      setHighlightedIndex(nextQuery.trim() ? 0 : -1);
    },
    [],
  );

  const handleInputPointerDown = useCallback(() => {
    setIsOpen(true);
  }, []);

  const handleBlur = useCallback(
    (event: FocusEvent<HTMLInputElement>) => {
      const container = containerRef.current;
      const next = event.relatedTarget as Node | null;
      if (container && next && container.contains(next)) {
        return;
      }
      close();
    },
    [close],
  );

  const handleToggle = useCallback(
    (event: ReactPointerEvent<HTMLButtonElement>) => {
      event.preventDefault();
      inputRef.current?.focus();
      if (isOpen) {
        close();
      } else {
        setIsOpen(true);
      }
    },
    [close, isOpen],
  );

  const handleDescriptionHoverEnter = useCallback(() => {
    setIsDescriptionHovered(true);
  }, []);

  const handleDescriptionHoverLeave = useCallback(() => {
    setIsDescriptionHovered(false);
  }, []);

  const handleDescriptionFocus = useCallback(() => {
    setIsDescriptionFocused(true);
  }, []);

  const handleDescriptionBlur = useCallback(() => {
    setIsDescriptionFocused(false);
  }, []);

  const handleOptionPick = useCallback(
    (option: ActionOption) => {
      close();
      inputRef.current?.focus();
      if (option.key !== value) {
        onChange(option);
      }
    },
    [close, onChange, value],
  );

  const openAt = useCallback(
    (fallback: "first" | "last") => {
      setIsOpen(true);
      if (filteredOptions.length === 0) {
        setHighlightedIndex(-1);
      } else if (selectedIndex >= 0) {
        setHighlightedIndex(selectedIndex);
      } else {
        setHighlightedIndex(fallback === "first" ? 0 : filteredOptions.length - 1);
      }
    },
    [filteredOptions.length, selectedIndex],
  );

  const handleKeyDown = useCallback(
    (event: KeyboardEvent<HTMLInputElement>) => {
      const count = filteredOptions.length;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (!isOpen) {
          openAt(event.key === "ArrowDown" ? "first" : "last");
          return;
        }
        setHighlightedIndex((prev) => {
          if (count === 0) {
            return -1;
          }
          if (event.key === "ArrowDown") {
            return prev + 1 >= count ? 0 : prev + 1;
          }
          return prev <= 0 ? count - 1 : prev - 1;
        });
      } else if ((event.key === "Home" || event.key === "End") && isOpen && query === null) {
        // With no active search, Home and End navigate the list.
        event.preventDefault();
        setHighlightedIndex(count === 0 ? -1 : event.key === "Home" ? 0 : count - 1);
      } else if (event.key === "Enter") {
        if (isOpen) {
          // Never submit the surrounding form from an open list.
          event.preventDefault();
          const chosen =
            highlightedIndex >= 0 ? filteredOptions[highlightedIndex] : undefined;
          if (chosen) {
            handleOptionPick(chosen);
          }
        }
      } else if (event.key === "Escape") {
        if (isOpen || query !== null) {
          event.preventDefault();
          close();
        }
      }
    },
    [close, filteredOptions, handleOptionPick, highlightedIndex, isOpen, openAt, query],
  );

  const popupStyle: CSSProperties = {
    position: "absolute",
    insetInlineStart: 0,
    insetInlineEnd: 0,
    top: "calc(100% + 0.25rem)",
    zIndex: 30,
    maxHeight: "20rem",
    overflowY: "auto",
  };

  const showListbox = isOpen && filteredOptions.length > 0;
  const activeDescendantId =
    showListbox && highlightedIndex >= 0 && highlightedIndex < filteredOptions.length
      ? `${listboxId}-option-${highlightedIndex}`
      : undefined;
  const describedByIds = [
    describedBy,
    isDescriptionOpen && hasLinkedDescription ? linkedDescriptionId : undefined,
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div
      ref={containerRef}
      className="skill-combobox"
      style={{ position: "relative" }}
    >
      <div
        className={
          hasLinkedDescription
            ? "skill-combobox-input-row skill-combobox-input-row--with-description"
            : "skill-combobox-input-row"
        }
      >
        <input
          ref={inputRef}
          id={inputId}
          type="text"
          autoComplete="off"
          role="combobox"
          aria-autocomplete="list"
          aria-expanded={showListbox}
          aria-controls={showListbox ? listboxId : undefined}
          aria-activedescendant={activeDescendantId}
          aria-describedby={describedByIds || undefined}
          aria-label={ariaLabel}
          value={query ?? committedText}
          placeholder={isOpen ? undefined : idlePlaceholder}
          data-step-field={dataStepField ?? "action"}
          data-action-key={value}
          {...(dataStepIndex !== undefined ? { "data-step-index": dataStepIndex } : {})}
          className={inputClassName}
          onChange={handleInputChange}
          onPointerDown={handleInputPointerDown}
          onKeyDown={handleKeyDown}
          onBlur={handleBlur}
        />
        <button
          type="button"
          className="skill-combobox-toggle"
          aria-label={isOpen ? "Hide actions" : "Show actions"}
          aria-expanded={isOpen}
          aria-controls={showListbox ? listboxId : undefined}
          tabIndex={-1}
          onPointerDown={handleToggle}
        >
          <svg
            aria-hidden="true"
            focusable="false"
            viewBox="0 0 12 8"
            width="12"
            height="8"
          >
            <path
              d="M1 1.5 L6 6.5 L11 1.5"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.6"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
        </button>
        {hasLinkedDescription ? (
          <button
            type="button"
            className="queue-info-toggle skill-combobox-description-toggle"
            aria-label="Skill description"
            aria-expanded={isDescriptionOpen}
            aria-controls={linkedDescriptionId}
            title="Skill description"
            onMouseEnter={handleDescriptionHoverEnter}
            onMouseLeave={handleDescriptionHoverLeave}
            onFocus={handleDescriptionFocus}
            onBlur={handleDescriptionBlur}
            onKeyDown={(event) => {
              if (event.key === "Escape" && isDescriptionOpen) {
                event.preventDefault();
                setIsDescriptionHovered(false);
                setIsDescriptionFocused(false);
              }
            }}
          >
            <svg aria-hidden="true" focusable="false" viewBox="0 0 12 12">
              <circle cx="6" cy="6" r="5" fill="none" stroke="currentColor" />
              <path
                d="M6 5.5v3"
                fill="none"
                stroke="currentColor"
                strokeLinecap="round"
              />
              <path
                d="M6 3.5h.01"
                fill="none"
                stroke="currentColor"
                strokeLinecap="round"
              />
            </svg>
          </button>
        ) : null}
      </div>
      {isOpen ? (
        <div className="skill-combobox-popup" style={popupStyle}>
          {showListbox ? (
            <ul
              id={listboxId}
              role="listbox"
              aria-label={ariaLabel}
              className="skill-combobox-listbox"
            >
              {filteredOptions.map((option, index) => {
                const optionId = `${listboxId}-option-${index}`;
                const badges = option.badges || [];
                return (
                  <li
                    id={optionId}
                    key={option.key}
                    role="option"
                    aria-selected={option.key === value}
                    aria-label={[option.label, ...badges].join(", ")}
                    aria-describedby={
                      option.description ? `${optionId}-description` : undefined
                    }
                    data-action-key={option.key}
                    data-highlighted={index === highlightedIndex ? "true" : undefined}
                    className="skill-combobox-option"
                    onPointerDown={(event) => {
                      event.preventDefault();
                      handleOptionPick(option);
                    }}
                    onMouseEnter={() => setHighlightedIndex(index)}
                  >
                    <span className="skill-combobox-option-heading">
                      <span className="skill-combobox-option-label">{option.label}</span>
                      {badges.length > 0 ? (
                        <span className="skill-combobox-option-badges">
                          {badges.map((badge) => (
                            <span key={badge} className="badge">
                              {badge}
                            </span>
                          ))}
                        </span>
                      ) : null}
                    </span>
                    {option.description ? (
                      <span
                        id={`${optionId}-description`}
                        className="skill-combobox-option-description"
                      >
                        {option.description}
                      </span>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className="small skill-combobox-empty" role="status">
              {query?.trim()
                ? "No actions match this search."
                : "No actions are available."}
            </p>
          )}
          {statusMessage ? (
            <p className="small skill-combobox-status" role="status">
              {statusMessage}
            </p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
