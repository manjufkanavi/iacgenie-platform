// SPDX-License-Identifier: MPL-2.0
import React, { useState, useRef, useEffect } from 'react';
import { LucideIcon, ChevronDown } from 'lucide-react';

interface Option {
  value: string;
  label: string;
  icon?: React.ReactNode;
}

interface ContextPillProps {
  label: string;
  icon?: LucideIcon;
  options: Option[];
  value: string;
  onChange: (val: string) => void;
  disabled?: boolean;
}

const ContextPill: React.FC<ContextPillProps> = ({ label, icon: Icon, options, value, onChange, disabled }) => {
  const [isOpen, setIsOpen] = useState(false);
  const pillRef = useRef<HTMLDivElement>(null);

  const selectedOption = options.find(o => o.value === value) || options[0];

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (pillRef.current && !pillRef.current.contains(event.target as Node)) {
        setIsOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  // Keyboard parity for the dropdown: Escape closes (focus returns to the
  // trigger), ArrowUp/ArrowDown walk the options, Home/End jump to the ends.
  const moveOptionFocus = (direction: 1 | -1 | 'first' | 'last') => {
    if (!pillRef.current) return;
    const items = Array.from(
      pillRef.current.querySelectorAll<HTMLElement>('[role="option"]')
    );
    if (items.length === 0) return;
    const active = document.activeElement as HTMLElement | null;
    const currentIndex = active ? items.indexOf(active) : -1;
    let nextIndex: number;
    if (direction === 'first') nextIndex = 0;
    else if (direction === 'last') nextIndex = items.length - 1;
    else nextIndex = (currentIndex + direction + items.length) % items.length;
    items[nextIndex]?.focus();
  };

  const handleKeyDown = (event: React.KeyboardEvent) => {
    if (!isOpen) {
      if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && !disabled) {
        event.preventDefault();
        setIsOpen(true);
      }
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      setIsOpen(false);
      pillRef.current?.querySelector('button')?.focus();
    } else if (event.key === 'ArrowDown') {
      event.preventDefault();
      moveOptionFocus(1);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      moveOptionFocus(-1);
    } else if (event.key === 'Home') {
      event.preventDefault();
      moveOptionFocus('first');
    } else if (event.key === 'End') {
      event.preventDefault();
      moveOptionFocus('last');
    }
  };

  return (
    <div className="relative inline-block text-left" ref={pillRef}>
      <button
        type="button"
        disabled={disabled}
        onClick={() => !disabled && setIsOpen(!isOpen)}
        onKeyDown={handleKeyDown}
        aria-haspopup="listbox"
        aria-expanded={isOpen}
        className={`inline-flex min-h-[44px] items-center gap-1.5 px-3 py-1.5 rounded-full text-sm font-medium transition-colors sm:min-h-0
          ${disabled ? 'opacity-50 cursor-not-allowed bg-slate-100 dark:bg-slate-800 text-slate-500' : 
            isOpen ? 'bg-orange-50 text-orange-600 dark:bg-orange-500/10 dark:text-orange-400' : 
            'bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-700 dark:text-slate-300'}
        `}
      >
        {Icon && <Icon className="w-4 h-4" />}
        <span className="text-xs text-slate-500 dark:text-slate-400 mr-1">{label}:</span>
        <span>{selectedOption?.label || value}</span>
        <ChevronDown className={`w-3 h-3 transition-transform ${isOpen ? 'rotate-180' : ''}`} />
      </button>

      {isOpen && (
        <div
          role="listbox"
          aria-label={label}
          className="absolute z-50 mt-2 w-56 rounded-xl bg-white dark:bg-slate-900 shadow-lg border border-slate-200 dark:border-slate-800 py-1 origin-top-left"
        >
          <div className="max-h-60 overflow-y-auto">
            {options.map((option) => (
              <button
                key={option.value}
                role="option"
                aria-selected={value === option.value}
                onClick={() => {
                  onChange(option.value);
                  setIsOpen(false);
                }}
                className={`w-full min-h-[44px] text-left px-4 py-2.5 text-sm flex items-center gap-2 hover:bg-slate-50 dark:hover:bg-slate-800 transition-colors sm:min-h-0
                  ${value === option.value ? 'bg-slate-50 dark:bg-slate-800/50 font-medium text-brand-primary' : 'text-slate-700 dark:text-slate-300'}
                `}
              >
                {option.icon && <span className="w-4 h-4 shrink-0">{option.icon}</span>}
                <span className="truncate">{option.label}</span>
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
};

export default ContextPill;
