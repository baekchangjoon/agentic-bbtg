package org.example.petclinic;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;

class OwnerServiceTest {

    @Test
    @DisplayName("existing owner is found")
    void existingOwner() {
        assertEquals(200, new OwnerService().status(1));
    }

    @Test
    void unknownOwner() {
        assertEquals(404, new OwnerService().status(7));
    }
}
