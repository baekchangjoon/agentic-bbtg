package org.example.petclinic;

import java.util.HashMap;
import java.util.Map;

/** What a GET /owners/{ownerId} controller would call. */
public final class OwnerService {
    private final Map<Integer, Owner> owners = new HashMap<Integer, Owner>();

    public OwnerService() {
        owners.put(1, new Owner(1, "Franklin"));
    }

    /** 200 with the owner, 404 when unknown, 400 when the id is not positive. */
    public int status(int ownerId) {
        if (ownerId <= 0) {
            return 400;
        }
        if (!owners.containsKey(ownerId)) {
            return 404;
        }
        return 200;
    }

    public Owner find(int ownerId) {
        return owners.get(ownerId);
    }

    public static void main(String[] args) {
        OwnerService service = new OwnerService();
        for (String arg : args) {
            System.out.println(arg + " -> " + service.status(Integer.parseInt(arg)));
        }
    }
}
