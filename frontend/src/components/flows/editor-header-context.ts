// What the editor's page hands its toolbar: the way back to the flows (a
// router link, which only the page can make) and the flow's name. Without a
// page (a test rendering the editor alone) the toolbar shows neither.

import { createContext, useContext, type ReactNode } from "react";

export interface EditorHeader {
  back: ReactNode;
  title: string;
}

export const EditorHeaderContext = createContext<EditorHeader | null>(null);

export const useEditorHeader = () => useContext(EditorHeaderContext);
