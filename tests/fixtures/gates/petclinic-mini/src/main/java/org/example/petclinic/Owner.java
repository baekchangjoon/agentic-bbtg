package org.example.petclinic;

public final class Owner {
    private final int id;
    private final String lastName;

    public Owner(int id, String lastName) {
        this.id = id;
        this.lastName = lastName;
    }

    public int getId() {
        return id;
    }

    public String getLastName() {
        return lastName;
    }
}
