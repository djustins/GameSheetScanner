import { apiFetch } from './client'

export const RATING_SKILLS = ['offense', 'defense', 'speed', 'aggression', 'goaltending'] as const
export type RatingSkill = (typeof RATING_SKILLS)[number]
export type Grade = 'A' | 'B' | 'C' | 'D'

export interface RatingTeam {
  id: number
  name: string
  coaches: string[]
  submitted_at: string | null
}

export interface RatingDivision {
  id: number
  year: number
  season: string
  age_group: string
  category: string | null
}

export type RatingPlayer = {
  player_id: number | null
  number: string
  name: string
} & Record<RatingSkill, Grade | null>

export interface TeamRatings {
  team: RatingTeam
  players: RatingPlayer[]
  submitted_at: string | null
}

export interface CoachRatingRow extends Record<RatingSkill, Grade | null> {
  player_id: number
  name: string
  team_name: string | null
  updated_at: string
}

// Public, no-login endpoints: the token in the texted link is the access.
export function getRatingLink(token: string): Promise<{ division: RatingDivision; teams: RatingTeam[] }> {
  return apiFetch(`/rate/${encodeURIComponent(token)}`)
}

export function getTeamRatings(token: string, teamId: number): Promise<TeamRatings> {
  return apiFetch(`/rate/${encodeURIComponent(token)}/teams/${teamId}`)
}

export function submitTeamRatings(
  token: string,
  teamId: number,
  ratings: ({ player_id: number } & Partial<Record<RatingSkill, Grade | null>>)[]
): Promise<TeamRatings> {
  return apiFetch(`/rate/${encodeURIComponent(token)}/teams/${teamId}`, {
    method: 'PUT',
    body: JSON.stringify({ ratings }),
  })
}

export function unlockTeamRatings(token: string, teamId: number): Promise<TeamRatings> {
  return apiFetch(`/rate/${encodeURIComponent(token)}/teams/${teamId}/unlock`, { method: 'POST' })
}

// Admin side.
export function getDivisionRatingLink(divisionId: number): Promise<{ token: string | null }> {
  return apiFetch(`/divisions/${divisionId}/rating-link`)
}

export function setDivisionRatingLink(divisionId: number, enabled: boolean): Promise<{ token: string | null }> {
  return apiFetch(`/divisions/${divisionId}/rating-link`, { method: 'PUT', body: JSON.stringify({ enabled }) })
}

export function getDivisionCoachRatings(
  divisionId: number
): Promise<{ ratings: CoachRatingRow[]; teams: RatingTeam[] }> {
  return apiFetch(`/divisions/${divisionId}/coach-ratings`)
}

export function ratingLinkUrl(token: string): string {
  return `${window.location.origin}/rate/${token}`
}
