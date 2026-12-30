import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseQueryResult,
  type UseMutationResult,
} from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { api } from "@/lib/api";
import type { RunDTO } from "@/lib/hooks";
import { browserTimezone } from "@/lib/timezones";
import type { CopilotStatus } from "@/lib/copilot-status";

export type { CopilotStatus } from "@/lib/copilot-status";

export interface CopilotAvatar {
  shape: "round" | "square" | "drop" | "star";
  color: "indigo" | "teal" | "amber" | "rose" | "slate" | "lime";
}

export interface CopilotProfileDTO {
  displayName: string;
  avatar: CopilotAvatar;
  pausedAt: string | null;
  status: CopilotStatus;
  activeCount: number;
  agentId: string;
  /** The messenger chosen for notices and approvals; null: the last used. */
  channel?: string | null;
  /** What it is called, also when it is no longer linked. */
  channelLabel?: string | null;
  /** The member's own time zone; null: the organisation's. */
  timezone?: string | null;
}

export interface ResponsibilityDTO {
  id: string;
  title: string;
  goal: string;
  state: "active" | "waiting" | "paused" | "done" | "cancelled";
  nextStep: string;
  notifyRule: string;
  originChannel: string | null;
  lastUpdateAt: string | null;
  createdAt: string;
  chatSessionId: string;
  /** Set, with its words left out, while a system they come from is blocked. */
  hiddenBecause?: "blocked" | null;
}

export interface FollowupDTO {
  id: string;
  responsibilityId: string;
  responsibilityTitle: string;
  kind: "once" | "cron";
  cronExpression: string | null;
  timezone: string | null;
  nextRunAt: string | null;
  endsAt: string | null;
  enabled: boolean;
  lastSkipReason: string | null;
  /** As of its responsibility, whose title it bears. */
  hiddenBecause?: "blocked" | null;
}

export interface CopilotNoteDTO {
  id: string;
  content: string;
  createdAt: string;
  /** "pending": a lesson the Copilot proposes, waiting for the member. */
  status?: string;
  /** "agent" (noted), "learned" (drawn from an outcome) or "manual". */
  origin?: string;
  /** Retired: recalled by no run, restorable. */
  archived?: boolean;
  /** "always": Oscar has it in full in every conversation; "lookup": its title. */
  kind?: "always" | "lookup";
  /** The first line for a note without a title of its own. */
  title?: string;
  /** From then on Oscar is no longer given it. */
  expiresAt?: string | null;
  /** The last day before that where the organisation is (2026-12-31). */
  lastDay?: string | null;
  /** Written or reworded by the caller: Oscar replaces it only when they agree. */
  writtenByMe?: boolean;
  /** From protected knowledge: Oscar reads it only when a question fits it, whatever `kind` says. */
  onlyWhenNeeded?: boolean;
  /** It may hold restricted content: only a turn on a local model is given it. */
  localModelOnly?: boolean;
  /** Why its text is kept back (`title` and `content` are empty then): "blocked", it is
   *  from a system the administrators have blocked for personal logins. */
  hidden?: string | null;
}

/** What the caller sets on a note of theirs. Null takes the title or the end off. */
export interface CopilotNoteFields {
  content?: string;
  kind?: "always" | "lookup";
  title?: string | null;
  lastDay?: string | null;
}

export const copilotKeys = {
  profile: ["copilot", "profile"] as const,
  responsibilities: ["copilot", "responsibilities"] as const,
  followups: ["copilot", "followups"] as const,
  delegations: ["copilot", "delegations"] as const,
  notes: ["copilot", "notes"] as const,
  skills: ["copilot", "skills"] as const,
};

export function useCopilotProfile(enabled = true): UseQueryResult<CopilotProfileDTO> {
  return useQuery({
    queryKey: copilotKeys.profile,
    enabled,
    queryFn: () => api.get<CopilotProfileDTO>("/copilot/profile"),
  });
}

export function useUpdateCopilotProfile(): UseMutationResult<
  CopilotProfileDTO,
  Error,
  { channel?: string | null; timezone?: string | null }
> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (change) => api.patch<CopilotProfileDTO>("/copilot/profile", change),
    onSuccess: (profile) => {
      qc.setQueryData(copilotKeys.profile, profile);
      qc.invalidateQueries({ queryKey: ["channels", "mine"] });
    },
  });
}

/** Tell the server this browser's time zone when it has another one stored. At most once
 *  while the page is open: with a second device in another zone the two would otherwise
 *  answer each other for ever. */
export function useReportTimezone(profile: CopilotProfileDTO | undefined): void {
  const reported = useRef(false);
  const { mutate } = useUpdateCopilotProfile();
  const stored = profile?.timezone;
  useEffect(() => {
    // undefined: not loaded yet, or a server that does not know it.
    if (stored === undefined || reported.current) return;
    reported.current = true;
    const here = browserTimezone();
    if (here !== stored) mutate({ timezone: here });
  }, [stored, mutate]);
}

export function usePauseCopilot(): UseMutationResult<CopilotProfileDTO, Error, void> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<CopilotProfileDTO>("/copilot/pause", {}),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: copilotKeys.profile });
      qc.invalidateQueries({ queryKey: copilotKeys.responsibilities });
      qc.invalidateQueries({ queryKey: copilotKeys.followups });
    },
  });
}

export function useResumeCopilot(): UseMutationResult<CopilotProfileDTO, Error, void> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<CopilotProfileDTO>("/copilot/resume", {}),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: copilotKeys.profile });
      qc.invalidateQueries({ queryKey: copilotKeys.responsibilities });
      qc.invalidateQueries({ queryKey: copilotKeys.followups });
    },
  });
}

export function useResponsibilities(): UseQueryResult<ResponsibilityDTO[]> {
  return useQuery({
    queryKey: copilotKeys.responsibilities,
    queryFn: () => api.get<ResponsibilityDTO[]>("/copilot/responsibilities"),
  });
}

export function useSetResponsibilityState(): UseMutationResult<
  ResponsibilityDTO,
  Error,
  { id: string; state: "active" | "paused" | "done" | "cancelled" }
> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, state }) =>
      api.patch<ResponsibilityDTO>(`/copilot/responsibilities/${id}`, { state }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: copilotKeys.responsibilities });
      qc.invalidateQueries({ queryKey: copilotKeys.followups });
      qc.invalidateQueries({ queryKey: copilotKeys.profile });
    },
  });
}

export function useFollowups(): UseQueryResult<FollowupDTO[]> {
  return useQuery({
    queryKey: copilotKeys.followups,
    queryFn: () => api.get<FollowupDTO[]>("/copilot/followups"),
  });
}

export function useEndFollowup(): UseMutationResult<void, Error, string> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/copilot/followups/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: copilotKeys.followups });
    },
  });
}

export function useCopilotDelegations(): UseQueryResult<RunDTO[]> {
  return useQuery({
    queryKey: copilotKeys.delegations,
    queryFn: () => api.get<RunDTO[]>("/copilot/delegations"),
  });
}

export function useCopilotNotes(): UseQueryResult<CopilotNoteDTO[]> {
  return useQuery({
    queryKey: copilotKeys.notes,
    queryFn: () => api.get<CopilotNoteDTO[]>("/copilot/notes"),
  });
}

export function useDeleteCopilotNote(): UseMutationResult<void, Error, string> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/copilot/notes/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: copilotKeys.notes });
    },
  });
}

/** Write a note in Oscar's memory of the caller. Refused with 409 and the notes in
 *  question (`detail.code`) when there are similar ones, or too many always present. */
export function useCreateCopilotNote(): UseMutationResult<
  CopilotNoteDTO,
  Error,
  CopilotNoteFields & { content: string; replaces?: string[]; keepBoth?: boolean }
> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (note) => api.post<CopilotNoteDTO>("/copilot/notes", note),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: copilotKeys.notes });
    },
  });
}

/** Change one of the caller's own notes (`PATCH /copilot/notes/{id}`): what is given. */
export function useUpdateCopilotNote(): UseMutationResult<
  CopilotNoteDTO,
  Error,
  { id: string } & CopilotNoteFields
> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...fields }) =>
      api.patch<CopilotNoteDTO>(`/copilot/notes/${encodeURIComponent(id)}`, fields),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: copilotKeys.notes });
    },
  });
}

/** Restore an archived note, or accept/reject a lesson the Copilot proposed. */
export function useCopilotNoteAction(
  action: "restore" | "accept" | "reject",
): UseMutationResult<CopilotNoteDTO, Error, string> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api.post<CopilotNoteDTO>(`/copilot/notes/${encodeURIComponent(id)}/${action}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: copilotKeys.notes });
    },
  });
}

// ---- The caller's own skill set (GET /copilot/skills and friends) ----

/** An organisation skill as the caller's Copilot stands to it. "everyone":
 *  an admin switched it on for all, not the caller's to change. */
export interface CopilotOrganisationSkillDTO {
  skillId: string;
  name: string;
  description: string;
  systems: string[];
  state: "everyone" | "mine" | "off";
}

/** A skill the caller wrote for their own Copilot. */
export interface CopilotOwnSkillDTO {
  id: string;
  name: string;
  description: string;
  instructions: string;
  enabled: boolean;
  updatedAt: string;
}

export interface CopilotMySkillsDTO {
  organisation: CopilotOrganisationSkillDTO[];
  own: CopilotOwnSkillDTO[];
  maxOwn: number;
}

export function useMyCopilotSkills(): UseQueryResult<CopilotMySkillsDTO> {
  return useQuery({
    queryKey: copilotKeys.skills,
    queryFn: () => api.get<CopilotMySkillsDTO>("/copilot/skills"),
  });
}

export function useChooseOrganisationSkill(): UseMutationResult<
  CopilotMySkillsDTO,
  Error,
  { skillId: string; enabled: boolean }
> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ skillId, enabled }) =>
      api.put<CopilotMySkillsDTO>(`/copilot/skills/organisation/${skillId}`, { enabled }),
    onSuccess: () => qc.invalidateQueries({ queryKey: copilotKeys.skills }),
  });
}

export interface OwnSkillInput {
  name: string;
  description: string;
  instructions: string;
}

/** Create (no `id`) or change one of the caller's own skills. */
export function useSaveOwnSkill(): UseMutationResult<
  CopilotOwnSkillDTO,
  Error,
  { id?: string } & Partial<OwnSkillInput> & { enabled?: boolean }
> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }) =>
      id
        ? api.patch<CopilotOwnSkillDTO>(`/copilot/skills/own/${id}`, body)
        : api.post<CopilotOwnSkillDTO>("/copilot/skills/own", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: copilotKeys.skills }),
  });
}

export function useDeleteOwnSkill(): UseMutationResult<void, Error, string> {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/copilot/skills/own/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: copilotKeys.skills }),
  });
}
