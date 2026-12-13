/** An exit's cancel not confirmed (yet), «Esci senza salvare» under «Calibrazione in corso»: see `cancel-photograph.mjs`. */
import { photograph, queuedOnTheNewConnection } from "./cancel-photograph.mjs";

photograph(["qSame", "qGw", "qDevices"]);
queuedOnTheNewConnection();
