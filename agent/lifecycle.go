package main

import (
	"fmt"
	"log"
	"os"
)

func (a *Agent) removePeer(asn int) error {
	interfaceName := fmt.Sprintf("dn42_%d", asn)
	if _, err := run("systemctl", "disable", "--now", "wg-quick@"+interfaceName); err != nil {
		log.Printf("stop WireGuard %s: %v", interfaceName, err)
	}
	for _, suffix := range birdPeerSuffixes() {
		// Clean both the current and the pre-alignment name so a delete works
		// whichever agent version wrote the file.
		for _, path := range []string{
			birdPeerConfigPath(a.config.BirdPeerDir, asn, suffix),
			birdLegacyPeerConfigPath(a.config.BirdPeerDir, asn, suffix),
		} {
			if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
				return err
			}
		}
	}
	if _, err := run("birdc", "configure"); err != nil {
		return err
	}
	if err := os.Remove(a.peerConfigPath(asn)); err != nil && !os.IsNotExist(err) {
		return err
	}
	return nil
}
