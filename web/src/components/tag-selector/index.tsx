'use client';

import { Check, Plus, X } from 'lucide-react';
import * as React from 'react';

import { Button } from '@/components/ui/button';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
} from '@/components/ui/command';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { cn } from '@/lib/utils';
import { useTranslation } from 'react-i18next';
import { Tooltip, TooltipContent, TooltipTrigger } from '../ui/tooltip';

interface TagSelectorProps {
  value?: string[];
  onChange?: (tags: string[]) => void;
  availableTags?: Array<[string, number]>; // [tagName, frequency]
  isLoading?: boolean;
  disabled?: boolean;
  placeholder?: string;
}

export function TagSelector({
  value = [],
  onChange,
  availableTags = [],
  isLoading = false,
  disabled = false,
  placeholder,
}: TagSelectorProps) {
  const { t } = useTranslation();
  const [open, setOpen] = React.useState(false);
  const [inputValue, setInputValue] = React.useState('');

  // 过滤掉已选择的标签
  const selectableTags = availableTags.filter(([tag]) => !value.includes(tag));

  const handleSelect = React.useCallback(
    (tag: string) => {
      if (value.includes(tag)) {
        onChange?.(value.filter((t) => t !== tag));
      } else {
        onChange?.([...value, tag]);
      }
      setInputValue('');
    },
    [value, onChange],
  );

  const handleRemove = React.useCallback(
    (tag: string) => {
      onChange?.(value.filter((t) => t !== tag));
    },
    [value, onChange],
  );

  const handleInputKeyDown = React.useCallback(
    (e: React.KeyboardEvent) => {
      if (e.key === 'Enter' && inputValue.trim()) {
        e.preventDefault();
        const tag = inputValue.trim();
        if (!value.includes(tag)) {
          onChange?.([...value, tag]);
        }
        setInputValue('');
      }
    },
    [inputValue, value, onChange],
  );

  return (
    <div className="flex flex-col gap-2">
      {/* 已选择的标签 */}
      {value.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {value.map((tag) => (
            <Tooltip key={tag}>
              <TooltipContent side="top">{tag}</TooltipContent>
              <TooltipTrigger asChild>
                <span
                  className={cn(
                    'inline-flex items-center gap-1 rounded-md border border-border-button bg-bg-card px-2 py-1 text-sm',
                    disabled ? 'pr-2' : 'pr-1',
                  )}
                >
                  <span className="max-w-32 truncate">{tag}</span>
                  {!disabled && (
                    <Button
                      variant="delete"
                      size="icon-xs"
                      onClick={() => handleRemove(tag)}
                      className="h-4 w-4"
                    >
                      <X className="h-3 w-3" />
                    </Button>
                  )}
                </span>
              </TooltipTrigger>
            </Tooltip>
          ))}
        </div>
      )}

      {/* 标签选择器 */}
      {!disabled && (
        <Popover open={open} onOpenChange={setOpen}>
          <PopoverTrigger asChild>
            <Button
              variant="outline"
              role="combobox"
              aria-expanded={open}
              className="justify-between w-full"
            >
              {placeholder || t('fileManager.selectTags', 'Select tags...')}
              <Plus className="ml-2 h-4 w-4 shrink-0 opacity-50" />
            </Button>
          </PopoverTrigger>
          <PopoverContent className="w-[300px] p-0" align="start">
            <Command>
              <CommandInput
                placeholder={t('fileManager.searchTags', 'Search tags...')}
                value={inputValue}
                onValueChange={setInputValue}
                onKeyDown={handleInputKeyDown}
              />
              <CommandEmpty>
                {inputValue.trim() ? (
                  <div className="py-4 text-center text-sm">
                    <p>
                      {t('fileManager.pressEnterToAdd', 'Press Enter to add')} "
                      {inputValue}"
                    </p>
                  </div>
                ) : (
                  <div className="py-4 text-center text-sm">
                    {t('fileManager.noTagsFound', 'No tags found')}
                  </div>
                )}
              </CommandEmpty>
              {isLoading ? (
                <div className="py-6 text-center text-sm">
                  {t('fileManager.loading', 'Loading...')}
                </div>
              ) : (
                <CommandGroup>
                  {/* 显示可选择的标签 */}
                  {selectableTags.map(([tag, frequency]) => (
                    <CommandItem
                      key={tag}
                      value={tag}
                      onSelect={() => handleSelect(tag)}
                    >
                      <Check
                        className={cn(
                          'mr-2 h-4 w-4',
                          value.includes(tag) ? 'opacity-100' : 'opacity-0',
                        )}
                      />
                      <span className="flex-1">{tag}</span>
                      <span className="text-xs text-text-secondary">
                        ({frequency})
                      </span>
                    </CommandItem>
                  ))}
                  {/* 如果有输入值且不在标签列表中，显示添加选项 */}
                  {inputValue.trim() &&
                    !selectableTags.some(
                      ([tag]) => tag === inputValue.trim(),
                    ) &&
                    !value.includes(inputValue.trim()) && (
                      <CommandItem
                        value={inputValue.trim()}
                        onSelect={() => handleSelect(inputValue.trim())}
                      >
                        <Plus className="mr-2 h-4 w-4" />
                        <span>
                          {t('fileManager.addTag', 'Add tag')}: "
                          {inputValue.trim()}"
                        </span>
                      </CommandItem>
                    )}
                </CommandGroup>
              )}
            </Command>
          </PopoverContent>
        </Popover>
      )}
    </div>
  );
}
