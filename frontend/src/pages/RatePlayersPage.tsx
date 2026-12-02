import { useState } from 'react'
import { useParams, useSearchParams } from 'react-router-dom'
import { Alert, Box, Button, Center, Group, Loader, NativeSelect, Select, Stack, Table, Text, Title } from '@mantine/core'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  getRatingLink,
  getTeamRatings,
  RATING_SKILLS,
  submitTeamRatings,
  unlockTeamRatings,
  type Grade,
  type RatingPlayer,
  type RatingSkill,
  type TeamRatings,
} from '../api/ratings'
import { divisionSeasonLabel } from '../utils/format'

const SKILL_LABELS: Record<RatingSkill, { full: string; short: string }> = {
  offense: { full: 'Offense', short: 'Off' },
  defense: { full: 'Defense', short: 'Def' },
  speed: { full: 'Speed', short: 'Spd' },
  aggression: { full: 'Aggression', short: 'Agg' },
  goaltending: { full: 'Goaltending', short: 'Goal' },
}
// Goaltending is blank for most players, so its empty value reads "N/A" (and
// doesn't count against "fully rated"); the other skills show a dash.
const blankLabel = (skill: RatingSkill) => (skill === 'goaltending' ? 'N/A' : '–')
const gradeOptions = (skill: RatingSkill) => [
  { value: '', label: blankLabel(skill) },
  ...['A', 'B', 'C', 'D'].map((g) => ({ value: g, label: g })),
]

type Draft = Record<number, Record<RatingSkill, Grade | null>>

function draftFrom(players: RatingPlayer[]): Draft {
  const draft: Draft = {}
  for (const p of players) {
    if (p.player_id != null) {
      draft[p.player_id] = Object.fromEntries(RATING_SKILLS.map((s) => [s, p[s]])) as Record<RatingSkill, Grade | null>
    }
  }
  return draft
}

/** The no-login page a texted ratings link opens: pick your team, grade each
 * player A-D on four skills, Submit to lock, Edit to change later. Built for
 * a phone first -- no app sidebar, short column headers, native pickers. */
export function RatePlayersPage() {
  const { token = '' } = useParams()
  const [params, setParams] = useSearchParams()
  const teamId = params.get('team') ? Number(params.get('team')) : null
  const queryClient = useQueryClient()

  const link = useQuery({ queryKey: ['rate', token], queryFn: () => getRatingLink(token), retry: false })
  const team = useQuery({
    queryKey: ['rate', token, teamId],
    queryFn: () => getTeamRatings(token, teamId!),
    enabled: teamId != null && link.isSuccess,
    retry: false,
  })

  // Reset the edits whenever fresh server data arrives (team change, submit, edit).
  const [draftSource, setDraftSource] = useState<TeamRatings | undefined>(undefined)
  const [draft, setDraft] = useState<Draft>({})
  if (team.data !== draftSource) {
    setDraftSource(team.data)
    setDraft(team.data ? draftFrom(team.data.players) : {})
  }

  const onSaved = (data: TeamRatings) => {
    queryClient.setQueryData(['rate', token, teamId], data)
    queryClient.invalidateQueries({ queryKey: ['rate', token], exact: true })
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }
  const submit = useMutation({
    mutationFn: () =>
      submitTeamRatings(
        token,
        teamId!,
        Object.entries(draft).map(([id, r]) => ({ player_id: Number(id), ...r }))
      ),
    onSuccess: onSaved,
  })
  const unlock = useMutation({ mutationFn: () => unlockTeamRatings(token, teamId!), onSuccess: onSaved })

  if (link.isLoading) {
    return (
      <Center mih="60vh">
        <Loader />
      </Center>
    )
  }
  if (link.isError || !link.data) {
    return (
      <Box p="md" maw={520} mx="auto">
        <Alert color="red" title="Link not working">
          {link.error?.message ?? 'This ratings link isn’t valid.'}
        </Alert>
      </Box>
    )
  }

  const { division, teams } = link.data
  const locked = team.data?.submitted_at != null
  const players = team.data?.players ?? []
  const ratable = players.filter((p) => p.player_id != null)
  // Fully rated: a goaltending grade on its own (a goalie), or all four skater skills.
  const filled = ratable.filter((p) => {
    const r = draft[p.player_id!]
    return !!r?.goaltending || RATING_SKILLS.every((s) => s === 'goaltending' || r?.[s])
  }).length

  const setGrade = (playerId: number, skill: RatingSkill, value: string) =>
    setDraft((d) => ({ ...d, [playerId]: { ...d[playerId], [skill]: (value || null) as Grade | null } }))

  return (
    <Box px="sm" py="md" maw={680} mx="auto">
      <Stack gap="sm">
        <div>
          <Title order={3}>Player Ratings</Title>
          <Text size="sm" c="dimmed">
            {divisionSeasonLabel(division)}
          </Text>
        </div>

        <Select
          label="Your team"
          placeholder="Pick your team"
          data={teams.map((t) => ({
            value: String(t.id),
            label: `${t.name}${t.coaches.length ? ` — ${t.coaches.join(', ')}` : ''}${t.submitted_at ? ' ✓' : ''}`,
          }))}
          value={teamId != null ? String(teamId) : null}
          onChange={(v) => setParams(v ? { team: v } : {}, { replace: true })}
          allowDeselect={false}
          size="md"
          comboboxProps={{ withinPortal: true }}
        />

        {teamId != null && team.isLoading && (
          <Center py="xl">
            <Loader />
          </Center>
        )}
        {team.isError && <Alert color="red">{team.error.message}</Alert>}

        {team.data && (
          <>
            {locked ? (
              <Alert color="green" title="Submitted">
                Your ratings are saved. Tap Edit at the bottom to change them.
              </Alert>
            ) : (
              <Text size="xs" c="dimmed">
                A = best, D = needs work. {filled} of {ratable.length} players fully rated.
              </Text>
            )}

            {players.length === 0 ? (
              <Text size="sm">No players on this team yet.</Text>
            ) : (
              <Table
                verticalSpacing={6}
                horizontalSpacing={4}
                striped
                style={{ tableLayout: 'fixed', width: '100%' }}
              >
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th ta="left">Name</Table.Th>
                    {RATING_SKILLS.map((s) => (
                      <Table.Th key={s} w={46} ta="center" px={1} fz="xs">
                        <Box component="span" hiddenFrom="sm">
                          {SKILL_LABELS[s].short}
                        </Box>
                        <Box component="span" visibleFrom="sm">
                          {SKILL_LABELS[s].full}
                        </Box>
                      </Table.Th>
                    ))}
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {players.map((p, i) => (
                    <Table.Tr key={p.player_id ?? `unlinked-${i}`}>
                      <Table.Td ta="left" style={{ overflowWrap: 'anywhere' }}>
                        <Text size="sm" lh={1.2}>
                          {p.name}
                        </Text>
                        {p.player_id == null && (
                          <Text size="xs" c="dimmed">
                            Can’t be rated yet
                          </Text>
                        )}
                      </Table.Td>
                      {RATING_SKILLS.map((s) => {
                        const value = p.player_id != null ? (draft[p.player_id]?.[s] ?? '') : ''
                        return (
                          <Table.Td key={s} ta="center" px={1}>
                            {locked || p.player_id == null ? (
                              <Text fw={600} size={value ? undefined : 'sm'}>{value || blankLabel(s)}</Text>
                            ) : (
                              <NativeSelect
                                aria-label={`${p.name} ${SKILL_LABELS[s].full}`}
                                data={gradeOptions(s)}
                                value={value}
                                onChange={(e) => setGrade(p.player_id!, s, e.currentTarget.value)}
                                size="sm"
                                rightSection={null}
                                rightSectionWidth={0}
                                styles={{ input: { paddingInline: 0, textAlign: 'center', textAlignLast: 'center', fontWeight: 600 } }}
                              />
                            )}
                          </Table.Td>
                        )
                      })}
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            )}

            {(submit.error || unlock.error) && <Alert color="red">{(submit.error ?? unlock.error)!.message}</Alert>}

            {ratable.length > 0 && (
              <Group grow mt="sm" mb="xl">
                {locked ? (
                  <Button size="md" variant="default" loading={unlock.isPending} onClick={() => unlock.mutate()}>
                    Edit
                  </Button>
                ) : (
                  <Button size="md" loading={submit.isPending} onClick={() => submit.mutate()}>
                    Submit
                  </Button>
                )}
              </Group>
            )}
          </>
        )}
      </Stack>
    </Box>
  )
}
