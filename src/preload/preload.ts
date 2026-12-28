import { contextBridge, ipcRenderer, webFrame } from 'electron'
import {
  IPC,
  type BridgeCommand,
  type BridgeEvent,
  type AppInfo,
  type BridgeMode,
  type ArtifactReadResult,
  type ArtifactIndexStats,
  type ArtifactNote,
  type ArtifactNoteCreateResult,
  type ArtifactNoteListResult,
  type ArtifactQuery,
  type ArtifactQueryResult,
  type ArtifactRevisionRow,
  type GatewayStatus,
  type SlackVerifyResult,
  type SlackManifestResult,
  type SimpleResult,
  type SkillRollupResult,
  type SkillListResult,
  type SkillReadResult,
  type SessionSearchResult,
} from '../shared/events.js'
import type { LedgerTurn } from '../shared/turnLedger.js'
import type { IslandAction, IslandDigest, IslandPaletteIndex } from '../shared/island.js'

type EventListener = (event: BridgeEvent) => void

const listeners = new Set<EventListener>()

ipcRenderer.on(IPC.bridgeEvent, (_e, payload: BridgeEvent) => {
  for (const l of listeners) {
    try {
      l(payload)
    } catch (err) {
      console.error('[preload] listener error', err)
    }
  }
})

const api = {
  onEvent(listener: EventListener): () => void {
    listeners.add(listener)
    return () => listeners.delete(listener)
  },
  async sendCommand(cmd: BridgeCommand): Promise<{ ok: boolean; error?: string }> {
    return ipcRenderer.invoke(IPC.sendCommand, cmd)
  },
  async getMode(): Promise<BridgeMode> {
    return ipcRenderer.invoke(IPC.getMode)
  },
  // Current webContents zoom factor (1 = 100%, 0.8 = zoomed out). The title
  // bar counter-scales its native-traffic-light inset by this so the logo
  // keeps a constant distance from the OS window buttons (which don't zoom).
  getZoomFactor(): number {
    return webFrame.getZoomFactor()
  },
  async requestDemoBurst(): Promise<{ ok: boolean }> {
    return ipcRenderer.invoke(IPC.requestDemoBurst)
  },
  async restartBridge(): Promise<{ ok: boolean; error?: string }> {
    return ipcRenderer.invoke(IPC.restartBridge)
  },
  /** Web, mail and System Settings links only; main refuses other schemes. */
  async openExternal(url: string): Promise<{ ok: boolean; error?: string }> {
    return ipcRenderer.invoke(IPC.openExternal, url)
  },
  /** Serve a widget document on its own scheme, under the widget policy. */
  async widgetServe(html: string): Promise<{ ok: boolean; url?: string; error?: string }> {
    return ipcRenderer.invoke(IPC.widgetServe, html)
  },
  /** Open a file in its default app. A file the OS would run is revealed in Finder. */
  async openPath(filePath: string): Promise<{ ok: boolean; revealed?: boolean; error?: string }> {
    return ipcRenderer.invoke(IPC.openPath, filePath)
  },
  async getAppInfo(): Promise<AppInfo> {
    return ipcRenderer.invoke(IPC.appInfo)
  },
  async sessionList(): Promise<{ ok: boolean; sessions?: any[]; error?: string }> {
    return ipcRenderer.invoke(IPC.sessionList)
  },
  /** Save a stored image (its freyja-media: address) where the owner picks. */
  async mediaDownload(url: string, name: string): Promise<{ ok: boolean; error?: string }> {
    return ipcRenderer.invoke(IPC.mediaDownload, url, name)
  },
  /** `missed`: events the saved session does not hold yet (its window crashed or closed mid-turn). */
  async sessionLoad(id: string): Promise<{ ok: boolean; session?: any; missed?: BridgeEvent[]; error?: string }> {
    return ipcRenderer.invoke(IPC.sessionLoad, id)
  },
  /** `previews`: new addresses for attachment previews that were sent inline, by `<message id>/<attachment id>`. */
  async sessionSave(payload: any): Promise<{ ok: boolean; bytes?: number; durationMs?: number; previews?: Record<string, string>; error?: string }> {
    return ipcRenderer.invoke(IPC.sessionSave, payload)
  },
  async sessionIndexSave(payload: any[]): Promise<{ ok: boolean; bytes?: number; durationMs?: number; error?: string }> {
    return ipcRenderer.invoke(IPC.sessionIndexSave, payload)
  },
  async sessionIndexPatch(payload: { rows: any[]; keep: string[] }): Promise<{ ok: boolean; bytes?: number; missing?: string[]; error?: string }> {
    return ipcRenderer.invoke(IPC.sessionIndexPatch, payload)
  },
  async sessionDelete(id: string): Promise<{ ok: boolean; error?: string }> {
    return ipcRenderer.invoke(IPC.sessionDelete, id)
  },
  async sessionHide(id: string): Promise<{ ok: boolean; error?: string }> {
    return ipcRenderer.invoke(IPC.sessionHide, id)
  },
  /** Ids of sessions on disk whose text matches every token of `query`. */
  async sessionSearch(query: string): Promise<SessionSearchResult> {
    return ipcRenderer.invoke(IPC.sessionSearch, query)
  },
  async compactionMetrics(sinceTs?: number): Promise<{ ok: boolean; rows?: any[]; error?: string }> {
    return ipcRenderer.invoke(IPC.compactionMetrics, sinceTs)
  },
  async getActionLedger(
    sessionId: string,
  ): Promise<{ ok: boolean; rows?: any[]; error?: string }> {
    return ipcRenderer.invoke(IPC.getActionLedger, sessionId)
  },
  async getTurnLedger(
    sessionId: string,
  ): Promise<{ ok: boolean; turns: LedgerTurn[]; error?: string }> {
    return ipcRenderer.invoke(IPC.getTurnLedger, sessionId)
  },
  async getBriefing(date?: string): Promise<{
    ok: boolean
    dates: string[]
    date: string | null
    json: any | null
    markdown: string | null
    brieferJobId: string | null
    error?: string
  }> {
    return ipcRenderer.invoke(IPC.getBriefing, date)
  },
  async getWorkingMemory(
    sessionId: string,
  ): Promise<{
    ok: boolean
    entities?: Record<string, any>
    overview?: {
      summary: string
      actionsCompleted: string[]
      updatedAt?: number
    } | null
    error?: string
  }> {
    return ipcRenderer.invoke(IPC.getWorkingMemory, sessionId)
  },
  async getRecall(
    sessionId: string,
    query?: string,
  ): Promise<{
    ok: boolean
    rows?: Array<{ role: string; turn_id: string | null; ts: number; text: string; snippet: string }>
    error?: string
  }> {
    return ipcRenderer.invoke(IPC.getRecall, sessionId, query)
  },
  async sessionExport(id: string): Promise<{
    ok: boolean
    cancelled?: boolean
    jsonPath?: string
    /** Three-view (raw / live / compactions) bundle sibling. */
    bundlePath?: string
    tracePath?: string
    error?: string
  }> {
    return ipcRenderer.invoke(IPC.sessionExport, id)
  },
  /** Save one file with the whole session: the training export, the raw
   *  transcript, whole tool results, telemetry and compactions. */
  async sessionDownload(id: string): Promise<{
    ok: boolean
    cancelled?: boolean
    path?: string
    error?: string
  }> {
    return ipcRenderer.invoke(IPC.sessionDownload, id)
  },
  async settingsGet(): Promise<{ ok: boolean; settings?: any; error?: string }> {
    return ipcRenderer.invoke(IPC.settingsGet)
  },
  async settingsUpdate(
    patch: any,
  ): Promise<{ ok: boolean; settings?: any; error?: string }> {
    return ipcRenderer.invoke(IPC.settingsUpdate, patch)
  },
  async artifactRead(
    filePath: string,
    /** Which part of a large text file: from a byte on, or up to a byte. */
    part?: { from?: number; before?: number },
  ): Promise<ArtifactReadResult> {
    return ipcRenderer.invoke(IPC.artifactRead, filePath, part)
  },
  async artifactWrite(
    filePath: string,
    content: string,
    /** Hash the editor read. A mismatch means an agent wrote to the file
     *  mid-edit, and the save is refused rather than clobbering it. */
    expectedSha256?: string | null,
  ): Promise<{
    ok: boolean
    stale?: boolean
    bytes?: number
    sha256?: string
    lines?: number
    error?: string
  }> {
    return ipcRenderer.invoke(IPC.artifactWrite, filePath, content, expectedSha256)
  },
  async artifactServeUrl(
    filePath: string,
  ): Promise<{ ok: boolean; url?: string; error?: string }> {
    return ipcRenderer.invoke(IPC.artifactServeUrl, filePath)
  },
  // ── Global artifact index ─────────────────────────────────
  async artifactIndexQuery(query: ArtifactQuery): Promise<ArtifactQueryResult> {
    return ipcRenderer.invoke(IPC.artifactIndexQuery, query)
  },
  async artifactIndexStats(): Promise<{
    ok: boolean
    stats?: ArtifactIndexStats
    error?: string
  }> {
    return ipcRenderer.invoke(IPC.artifactIndexStats)
  },
  async artifactIndexRevisions(
    filePath: string,
  ): Promise<{ ok: boolean; rows: ArtifactRevisionRow[]; error?: string }> {
    return ipcRenderer.invoke(IPC.artifactIndexRevisions, filePath)
  },
  // ── Artifact notes ────────────────────────────────────────
  async artifactNoteList(filePath?: string): Promise<ArtifactNoteListResult> {
    return ipcRenderer.invoke(IPC.artifactNoteList, filePath)
  },
  async artifactNoteCreate(input: {
    artifactPath: string
    body: string
    anchor: { startLine: number; endLine: number; quote: string } | null
    targetSessionId?: string
  }): Promise<ArtifactNoteCreateResult> {
    return ipcRenderer.invoke(IPC.artifactNoteCreate, input)
  },
  async artifactNoteResolve(
    id: string,
  ): Promise<{ ok: boolean; note?: ArtifactNote; error?: string }> {
    return ipcRenderer.invoke(IPC.artifactNoteResolve, id)
  },
  // ── Gateway / Slack setup ─────────────────────────────────
  async gatewayStatus(): Promise<GatewayStatus> {
    return ipcRenderer.invoke(IPC.gatewayStatus)
  },
  async gatewayInstall(): Promise<SimpleResult> {
    return ipcRenderer.invoke(IPC.gatewayInstall)
  },
  async gatewayUninstall(): Promise<SimpleResult> {
    return ipcRenderer.invoke(IPC.gatewayUninstall)
  },
  async gatewayStart(): Promise<SimpleResult> {
    return ipcRenderer.invoke(IPC.gatewayStart)
  },
  async gatewayStop(): Promise<SimpleResult> {
    return ipcRenderer.invoke(IPC.gatewayStop)
  },
  async slackManifest(): Promise<SlackManifestResult> {
    return ipcRenderer.invoke(IPC.slackManifest)
  },
  async slackCopyManifest(): Promise<SimpleResult> {
    return ipcRenderer.invoke(IPC.slackCopyManifest)
  },
  async slackVerifyTokens(
    botToken: string,
    appToken: string,
  ): Promise<SlackVerifyResult> {
    return ipcRenderer.invoke(IPC.slackVerifyTokens, botToken, appToken)
  },
  async slackSaveTokens(
    botToken: string,
    appToken: string,
  ): Promise<SimpleResult> {
    return ipcRenderer.invoke(IPC.slackSaveTokens, botToken, appToken)
  },
  async slackSetAllowlist(
    teamId: string,
    userIds: string[],
    enforce: boolean,
  ): Promise<SimpleResult> {
    return ipcRenderer.invoke(IPC.slackSetAllowlist, teamId, userIds, enforce)
  },
  async slackGetConfig(): Promise<{
    ok: boolean
    enforce?: boolean
    allowedByWorkspace?: Record<string, string[]>
    error?: string
  }> {
    return ipcRenderer.invoke(IPC.slackGetConfig)
  },
  async llmKeysProbe(): Promise<import('../shared/events').LlmKeysProbeResult> {
    return ipcRenderer.invoke(IPC.llmKeysProbe)
  },
  // ── Skill-learning surface ────────────────────────────────
  async skillRollup(skillName: string): Promise<SkillRollupResult> {
    return ipcRenderer.invoke(IPC.skillRollup, skillName)
  },
  async skillListCandidates(): Promise<SkillListResult> {
    return ipcRenderer.invoke(IPC.skillListCandidates)
  },
  async skillListRejected(limit?: number): Promise<SkillListResult> {
    return ipcRenderer.invoke(IPC.skillListRejected, limit)
  },
  async skillListPromoted(limit?: number): Promise<SkillListResult> {
    return ipcRenderer.invoke(IPC.skillListPromoted, limit)
  },
  async skillReadFile(skillName: string): Promise<SkillReadResult> {
    return ipcRenderer.invoke(IPC.skillReadFile, skillName)
  },
  async skillSave(skillName: string, body: string): Promise<SimpleResult & { path?: string }> {
    return ipcRenderer.invoke(IPC.skillSave, skillName, body)
  },
  async skillOpen(skillName: string): Promise<SimpleResult & { path?: string }> {
    return ipcRenderer.invoke(IPC.skillOpen, skillName)
  },
  async skillCandidateDiff(
    candidateId: string,
  ): Promise<import('../shared/events').SkillCandidateDiffResult> {
    return ipcRenderer.invoke(IPC.skillCandidateDiff, candidateId)
  },
  async fsCompletePath(prefix: string): Promise<import('../shared/events').PathCompletionResult> {
    return ipcRenderer.invoke(IPC.fsCompletePath, prefix)
  },
  // ── ⌘K palette intent (Jev) ───────────────────────────────
  async jevClassify(query: string): Promise<import('../shared/events').JevPaletteDecision> {
    return ipcRenderer.invoke(IPC.jevClassify, query)
  },
  async palettePrs(scope: string, repo?: string): Promise<import('../shared/events').PalettePrResult> {
    return ipcRenderer.invoke(IPC.palettePrs, scope, repo)
  },
  async paletteClipboard(): Promise<import('../shared/events').PaletteClipboard> {
    return ipcRenderer.invoke(IPC.paletteClipboard)
  },
  async paletteReveal(filePath: string): Promise<void> {
    return ipcRenderer.invoke(IPC.paletteReveal, filePath)
  },
  async paletteOpenExternal(url: string): Promise<void> {
    return ipcRenderer.invoke(IPC.paletteOpenExternal, url)
  },
  // ── Voice (Galdr) ─────────────────────────────────────────
  // Main-process ⌥Space globalShortcut → renderer. Voice commands
  // themselves flow through the generic sendCommand path; this is the
  // only voice-specific preload surface.
  onVoiceToggle(listener: () => void): () => void {
    const handler = () => {
      try {
        listener()
      } catch (err) {
        console.error('[preload] voice toggle listener error', err)
      }
    }
    ipcRenderer.on(IPC.voiceToggle, handler)
    return () => {
      ipcRenderer.removeListener(IPC.voiceToggle, handler)
    }
  },
  // ── Island ────────────────────────────────────────────────
  // The main renderer feeds the island window a digest of its store and
  // performs the actions the island sends back (shared/island.ts).
  async islandDigest(digest: IslandDigest): Promise<{ ok: boolean }> {
    return ipcRenderer.invoke(IPC.islandDigest, digest)
  },
  async islandPalette(index: IslandPaletteIndex): Promise<{ ok: boolean }> {
    return ipcRenderer.invoke(IPC.islandPalette, index)
  },
  onIslandPerform(listener: (action: IslandAction) => void): () => void {
    const handler = (_e: unknown, action: IslandAction) => {
      try {
        listener(action)
      } catch (err) {
        console.error('[preload] island action listener error', err)
      }
    }
    ipcRenderer.on(IPC.islandPerform, handler)
    return () => {
      ipcRenderer.removeListener(IPC.islandPerform, handler)
    }
  },
} as const

export type HarnessApi = typeof api

contextBridge.exposeInMainWorld('harness', api)
