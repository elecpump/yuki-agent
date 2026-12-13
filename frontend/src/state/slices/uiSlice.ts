import type { StateCreator } from "zustand";

export interface UiSlice {
  consoleOpen: boolean;
  toggleConsole: () => void;
}

export const createUiSlice: StateCreator<UiSlice, [], [], UiSlice> = (set) => ({
  consoleOpen: false,
  toggleConsole: () => set((state) => ({ consoleOpen: !state.consoleOpen })),
});
