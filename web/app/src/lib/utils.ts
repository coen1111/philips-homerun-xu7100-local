import { type ClassValue, clsx } from 'clsx';
import { twMerge } from 'tailwind-merge';
export function cn(...inputs: ClassValue[]) {
	return twMerge(clsx(inputs));
}

// Types the shadcn-svelte components import (type-only: nothing changes at runtime).
export type WithElementRef<T, U extends HTMLElement = HTMLElement> = T & { ref?: U | null };
