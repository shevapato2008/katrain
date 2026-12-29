import { createContext, useContext, useState, useEffect, useCallback, useMemo, type ReactNode } from 'react';
import { API, type VisionReferenceStatus, type VisionStatusResponse } from '../../api';
import { deepEqual } from './deepEqual';

export interface VisionStatus {
  enabled: boolean;
  cameraConnected: boolean;
  poseLocked: boolean;
  syncState: string;
  boundSessionId: string | null;
  recognitionReady: boolean;
  ledConnected: boolean | null;
  referenceStatus?: VisionReferenceStatus;
  referenceReason?: string | null;
  referenceTargetNodeId?: number | null;
  referenceTargetRevision?: number | null;
  referenceSourceNodeId?: number | null;
  referenceSourceRevision?: number | null;
}

interface VisionContextType {
  visionStatus: VisionStatus;
  loaded: boolean;
  isVisionEnabled: boolean;
  refreshStatus: () => Promise<VisionStatus | null>;
}

const DEFAULT_STATUS: VisionStatus = {
  enabled: false,
  cameraConnected: false,
  poseLocked: false,
  syncState: 'idle',
  boundSessionId: null,
  recognitionReady: false,
  ledConnected: null,
  referenceStatus: 'unavailable',
  referenceReason: null,
  referenceTargetNodeId: null,
  referenceTargetRevision: null,
  referenceSourceNodeId: null,
  referenceSourceRevision: null,
};

const VisionContext = createContext<VisionContextType | undefined>(undefined);

const POLL_INTERVAL_MS = 3000;

const mapResponse = (r: VisionStatusResponse): VisionStatus => ({
  enabled: r.enabled,
  cameraConnected: r.camera_connected,
  poseLocked: r.pose_locked,
  syncState: r.sync_state,
  boundSessionId: r.bound_session_id,
  recognitionReady: r.recognition_ready ?? false,
  ledConnected: r.led_connected ?? null,
  referenceStatus: r.reference_status ?? 'unavailable',
  referenceReason: r.reference_reason ?? null,
  referenceTargetNodeId: r.reference_target_node_id ?? null,
  referenceTargetRevision: r.reference_target_revision ?? null,
  referenceSourceNodeId: r.reference_source_node_id ?? null,
  referenceSourceRevision: r.reference_source_revision ?? null,
});

export const VisionProvider = ({ children }: { children: ReactNode }) => {
  const [visionStatus, setVisionStatus] = useState<VisionStatus>(DEFAULT_STATUS);
  const [loaded, setLoaded] = useState(false);

  const refreshStatus = useCallback(async () => {
    try {
      const response = await API.visionStatus();
      const next = mapResponse(response);
      setVisionStatus((previous) => (deepEqual(previous, next) ? previous : next));
      setLoaded(true);
      return next;
    } catch (err) {
      console.error('Failed to fetch vision status', err);
      setVisionStatus((previous) => (previous.ledConnected === null ? previous : { ...previous, ledConnected: null }));
      return null;
    }
  }, []);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- initial network poll is asynchronous
    refreshStatus();
    const interval = setInterval(refreshStatus, POLL_INTERVAL_MS);
    return () => clearInterval(interval);
  }, [refreshStatus]);

  const value = useMemo<VisionContextType>(
    () => ({ visionStatus, loaded, isVisionEnabled: visionStatus.enabled, refreshStatus }),
    [visionStatus, loaded, refreshStatus],
  );

  return (
    <VisionContext.Provider value={value}>
      {children}
    </VisionContext.Provider>
  );
};

// eslint-disable-next-line react-refresh/only-export-components
export const useVision = () => {
  const ctx = useContext(VisionContext);
  if (!ctx) throw new Error('useVision must be used within a VisionProvider');
  return ctx;
};

// eslint-disable-next-line react-refresh/only-export-components
export const useOptionalVision = () => useContext(VisionContext);
