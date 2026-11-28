import { useEffect, useState, type RefObject } from 'react';

/** Canvas stays painted until a render, so use the loaded digit face to trigger one redraw. */
export function useKioskCanvasDigits(canvasRef: RefObject<HTMLCanvasElement | null>) {
  const [prefix, setPrefix] = useState('');

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !document.fonts) return;
    const family = getComputedStyle(canvas).getPropertyValue('--kiosk-digit-font').trim();
    if (!family) return;

    let active = true;
    // The local faces may be missing, or only one weight may be installed.
    Promise.allSettled([400, 700].map(weight => document.fonts.load(`${weight} 16px ${family}`, '0123456789')))
      .then(faces => {
        if (active && faces.some(face => face.status === 'fulfilled' && face.value.length > 0)) {
          setPrefix(`${family}, `);
        }
      });
    return () => { active = false; };
  }, [canvasRef]);

  return prefix;
}
