import { Badge, Button, CopyButton, Group, Paper, Stack, Table, Text, TextInput, Title } from '@mantine/core'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useAuth } from '../auth/AuthContext'
import {
  getDivisionCoachRatings,
  getDivisionRatingLink,
  RATING_SKILLS,
  ratingLinkUrl,
  setDivisionRatingLink,
} from '../api/ratings'

/** Evals page section: the no-login ratings link an admin texts to this
 * division's coaches (make, copy, turn off), which teams have submitted,
 * and every rating entered so far. */
export function CoachRatingsPanel({ divisionId }: { divisionId: number }) {
  const { user } = useAuth()
  const isAdmin = !!user?.is_admin
  const queryClient = useQueryClient()
  const linkQuery = useQuery({
    queryKey: ['rating-link', divisionId],
    queryFn: () => getDivisionRatingLink(divisionId),
    enabled: isAdmin,
  })
  const { data } = useQuery({
    queryKey: ['coach-ratings', divisionId],
    queryFn: () => getDivisionCoachRatings(divisionId),
  })
  const setLink = useMutation({
    mutationFn: (enabled: boolean) => setDivisionRatingLink(divisionId, enabled),
    onSuccess: (result) => queryClient.setQueryData(['rating-link', divisionId], result),
  })

  const token = linkQuery.data?.token ?? null
  const url = token ? ratingLinkUrl(token) : null
  const teams = data?.teams ?? []
  const ratings = data?.ratings ?? []

  return (
    <Stack>
      <Title order={3}>Coach Ratings</Title>
      {isAdmin && (
        <Paper withBorder p="md">
          <Stack gap="xs">
            <Text size="sm" c="dimmed">
              Text this link to the division’s coaches. Anyone with it can pick a team and rate its players — no
              login. Making a new link turns the old one off.
            </Text>
            {url ? (
              <>
                <TextInput value={url} readOnly onFocus={(e) => e.currentTarget.select()} />
                <Group gap="xs">
                  <CopyButton value={url}>
                    {({ copied, copy }) => (
                      <Button size="xs" onClick={copy} color={copied ? 'teal' : undefined}>
                        {copied ? 'Copied' : 'Copy link'}
                      </Button>
                    )}
                  </CopyButton>
                  <Button
                    size="xs"
                    variant="default"
                    component="a"
                    href={`sms:?&body=${encodeURIComponent(`Please rate your players: ${url}`)}`}
                  >
                    Text it
                  </Button>
                  <Button size="xs" variant="default" loading={setLink.isPending} onClick={() => setLink.mutate(true)}>
                    New link
                  </Button>
                  <Button size="xs" variant="subtle" color="red" onClick={() => setLink.mutate(false)}>
                    Turn off
                  </Button>
                </Group>
              </>
            ) : (
              <Group>
                <Button size="xs" loading={setLink.isPending} onClick={() => setLink.mutate(true)}>
                  Create ratings link
                </Button>
              </Group>
            )}
          </Stack>
        </Paper>
      )}

      {teams.length > 0 && (
        <Group gap="xs">
          {teams.map((t) => (
            <Badge key={t.id} variant={t.submitted_at ? 'filled' : 'outline'} color={t.submitted_at ? 'green' : 'gray'}>
              {t.name}: {t.submitted_at ? 'submitted' : 'not yet'}
            </Badge>
          ))}
        </Group>
      )}

      {ratings.length === 0 ? (
        <Text size="sm">No coach ratings entered yet.</Text>
      ) : (
        <Table.ScrollContainer minWidth={600}>
          <Table striped highlightOnHover>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>Team</Table.Th>
                <Table.Th>Player</Table.Th>
                <Table.Th>Offense</Table.Th>
                <Table.Th>Defense</Table.Th>
                <Table.Th>Speed</Table.Th>
                <Table.Th>Aggression</Table.Th>
                <Table.Th>Goaltending</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {ratings.map((r) => (
                <Table.Tr key={r.player_id}>
                  <Table.Td>{r.team_name ?? '—'}</Table.Td>
                  <Table.Td>{r.name}</Table.Td>
                  {RATING_SKILLS.map((s) => (
                    <Table.Td key={s}>{r[s] ?? (s === 'goaltending' ? 'N/A' : '—')}</Table.Td>
                  ))}
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
    </Stack>
  )
}
